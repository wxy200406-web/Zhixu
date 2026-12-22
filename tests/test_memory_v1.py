import json
import os
from datetime import timedelta

import pytest
from sqlalchemy import inspect, select
from test_memory_write import send, drain, items

from education.business.common import emit
from education.config import Settings
from education.core.types import Actor, DomainError
from education.infrastructure.database import JobRow, append_message, get_entity, put_entity
from education.infrastructure.llm import ModelReply
from education.memory.layered import Record, append_records
from education.memory.batches import register_turn
from education.memory.lifecycle import MemoryLifecycle
from education.memory.models import MemoryItem, MemoryAccessLog, MemorySource, MemoryEvidence


def test_memory_schema(env):
    columns = {c["name"]:c for c in inspect(env[2].engine).get_columns("memory_items")}
    assert all(columns[key]["nullable"] for key in ("layer", "event_at", "scenarios"))
    cfg = Settings()
    assert (cfg.memory_batch_size, cfg.memory_overlap_size, cfg.memory_top_k, cfg.memory_alpha) == (10,3,5,.7)
    with pytest.raises(ValueError):
        Settings(memory_batch_size=0)


def put_records(env, specs):
    app, _, database, clock = env
    cfg = app.state.runtime.settings
    cfg.memory_enabled = True
    actor = Actor("S1")
    with database.transaction() as db:
        event = emit(db, clock, actor, "test_memory", {})
        for mid, role in (("u1","user"),("u2","user"),("a1","assistant")):
            append_message(db, dict(message_id=mid,student_id="S1",session_id="SES1",role=role,
                content="2026-12-01 和 2026-12-02 我都算错了。以后先举例。",created_at=clock.now().isoformat()))
        ids = append_records(db,actor,MemoryLifecycle(clock,cfg),[Record(**s) for s in specs],
                             ["u1","u2","a1"],event["event_id"])
        return [db.get(MemoryItem,i) for i in ids]


def test_layer_keys_and_event_time(env):
    pref = dict(layer="L1", content="先  举例",source_ids=["u1"])
    scene = pref | dict(layer="L2",scenarios=["exercise","tutoring"])
    event = dict(layer="L3", content="算错了", source_ids=["u1"],event_at="2026-12-01")
    a,b,c,d,e,f,g,h = put_records(env,[pref,pref|dict(content="先 举例",source_ids=["u2"]),
        scene,scene|dict(scenarios=["tutoring","exercise"]),scene|dict(scenarios=["exercise"]),
        event,event,event|dict(source_ids=["u2"],event_at="2000-01-01")])
    assert a==b and c==d and c!=e and f==g and f!=h
    assert f.event_at=="2026-12-01" and h.event_at is None and f.created_at.date().isoformat()!=f.event_at
    with pytest.raises(ValueError):
        Record(**(scene|dict(scenarios=[])))


@pytest.mark.parametrize("mid",["a1","other"])
def test_no_assistant_or_external_sources(env,mid):
    with pytest.raises(DomainError):
        put_records(env,[dict(layer="L1",content="偏好",source_ids=[mid])])


def test_shared_recall(env, monkeypatch):
    records = [dict(layer="L1",content="多举例"),dict(layer="L2",scenarios=["planning"],content="留休息时间")]
    records += [dict(layer="L3",content=text) for text in ["函数","错题"]]
    put_records(env,[r | dict(source_ids=["u1"]) for r in records])
    reader = env[0].state.memory_reader
    reader.settings.memory_top_k = 1
    retriever = reader.retrieval
    retriever.lifecycle.settings.embedding_provider = "local"
    monkeypatch.setattr(retriever.embedding, "encode", lambda texts: [[1,0] if t=="错题" or t=="函数图" else [-1,0] if t=="函数" else [0,1] for t in texts])
    with env[2].transaction() as db:
        results, trace = retriever.retrieve(db, "S1","函数图")
        assert trace["mode"]=="weighted_rrf" and trace["fallback"] is None
        assert [v.content for v in results] == ["错题"] and trace["pool_size"] == 4
        reader.settings.memory_alpha = 0
        other,_ = retriever.retrieve(db,"S1","函数图")
        assert other[0].content=="函数"
        assert not retriever.retrieve(db,"S2","函数图")[0]


class MockModel:
    def __init__(self):
        self.batches, self.answers = [], []

    async def complete(self, messages, tools, max_tokens):
        if "三层长期记忆提取器" in messages[0]["content"]:
            data = json.loads(messages[1]["content"])
            self.batches.append(data)
            mid = data["batch"][0]["user"]["id"]
            memories = [
                dict(layer="L1",content="长期偏好简短回答",source_ids=[mid]),
                dict(layer="L2",content="出题时不要附答案",scenarios=["exercise"],source_ids=[mid]),
                dict(layer="L3",content="解函数题时漏掉了定义域",source_ids=[mid])]
            content = json.dumps(dict(memories=memories),ensure_ascii=False)
        else:
            self.answers.append((messages,tools))
            content = "收到。"
        return ModelReply({"role":"assistant","content":content},100,50,"mock")


def setup_model(env, size=10):
    app = env[0]
    cfg = app.state.runtime.settings
    cfg.memory_enabled = True
    cfg.memory_batch_size = size
    app.state.worker.llm = app.state.runtime.llm = MockModel()
    return app.state.worker.llm


TEXT = "我一直喜欢简短回答，以后出题时不要附答案。今天做函数题又漏掉了定义域。"


class EvidenceModel:
    def __init__(self):
        self.records = []
        self.calls = []

    async def complete(self, messages, tools, max_tokens):
        self.calls.append(json.loads(messages[1]["content"]))
        content = json.dumps({"memories":self.records}, ensure_ascii=False)
        return ModelReply({"role":"assistant","content":content}, 100, 50, "mock")


def event_record(content, *ids):
    return dict(layer="L3", content=content, source_ids=list(ids))


def queue_ten(env, start):
    app, _, database, clock = env
    with database.transaction() as db:
        for i in range(start, start+10):
            actor = Actor("S1", "SES1", f"run-{i}")
            for role, mid in (("user",f"u{i}"), ("assistant",f"a{i}")):
                append_message(db, dict(message_id=mid, student_id="S1", session_id="SES1",
                    run_id=actor.run_id, role=role, content=f"练习{i}，做了{i}题，漏看条件",
                    created_at=clock.now().isoformat()))
            register_turn(db, clock, app.state.runtime.settings, actor, f"a{i}")


@pytest.fixture
def evidence_model(env):
    env[0].state.runtime.settings.memory_enabled = True
    model = env[0].state.worker.llm = EvidenceModel()
    model.records = [event_record("练习8做了8题", "u8")]
    queue_ten(env, 1)
    drain(env)
    assert [m["content"] for m in items(env)] == ["练习8做了8题"]
    queue_ten(env, 11)
    return model


@pytest.mark.parametrize("sources", [("u11",), ("u8","u11"), ("u8",)], ids=["new","mixed","overlap"])
def test_batch_legal_sources(env, evidence_model, sources):
    evidence_model.records = [event_record("练习时漏看条件", *sources)]
    results = drain(env)
    assert not [r for r in results if r.get("error")], results
    assert {m["content"] for m in items(env)} == {"练习8做了8题","练习时漏看条件"}
    with env[2].transaction() as db:
        saved = db.scalar(select(MemoryItem).where(MemoryItem.content=="练习时漏看条件"))
        assert set(saved.attributes["source_ids"]) == set(sources)
        assert set(db.scalars(select(MemoryEvidence.source_id).where(
            MemoryEvidence.memory_id == saved.memory_id))) == set(sources)
        assert get_entity(db,"memory_cursor","S1","S1")["processed"] == 20
        assert set(db.scalars(select(MemorySource.source_id))) == {f"u{i}" for i in range(1,21)}


def test_overlap_duplicate_does_not_block_next_batch(env, evidence_model):
    before = items(env)[0]["memory_id"]
    drain(env)
    assert [m["memory_id"] for m in items(env)] == [before]
    queue_ten(env, 21)
    evidence_model.records = [event_record("练习20和21漏看条件", "u20", "u21")]
    drain(env)
    assert len(items(env)) == 2
    assert [[p["user"]["id"] for p in c["batch"]] for c in evidence_model.calls] == [
        [f"u{i}" for i in range(start,start+10)] for start in (1,11,21)]
    assert [p["user"]["id"] for p in evidence_model.calls[-1]["overlap"]] == ["u18","u19","u20"]
    with env[2].transaction() as db:
        state = get_entity(db,"memory_cursor","S1","S1")
        assert state["processed"] == 30 and not state["pending"]
        assert set(db.scalars(select(MemorySource.source_id))) == {f"u{i}" for i in range(1,31)}


@pytest.mark.parametrize("invalid", ["unknown","foreign","u7","a8","a11","memory"])
def test_illegal_evidence_rolls_back_whole_batch(env, evidence_model, invalid):
    if invalid == "foreign":
        with env[2].transaction() as db:
            append_message(db, dict(student_id="S2", session_id="SES2", message_id="foreign",
                role="user", content="另一位学生", created_at=env[3].now().isoformat()))
    if invalid == "memory":
        invalid = items(env)[0]["memory_id"]
    evidence_model.records = [event_record("练习11漏看条件","u11"),
                              event_record("练习12漏看条件","u12",invalid)]
    assert any(r.get("error")=="validation_failed" for r in drain(env))
    assert [m["content"] for m in items(env)] == ["练习8做了8题"]
    with env[2].transaction() as db:
        state = get_entity(db,"memory_cursor","S1","S1")
        assert state["processed"] == 10 and len(state["pending"]) == 10
        assert db.get(MemorySource,"u11") is None


def test_overlap_transaction_failure_and_retry(env, evidence_model, monkeypatch):
    evidence_model.records = [event_record("练习8漏看条件","u8"),event_record("练习11漏看条件","u11")]
    class Fault:
        def before_worker_commit(self, job):
            if job.task_type=="memory_batch":
                raise RuntimeError("abort commit")
    with monkeypatch.context() as m:
        m.setattr(env[0].state.worker.services,"faults",Fault(),raising=False)
        assert any(r.get("error")=="RuntimeError" for r in drain(env))
    with env[2].transaction() as db:
        state = get_entity(db,"memory_cursor","S1","S1")
        assert state["processed"] == 10 and len(state["pending"]) == 10
        assert db.get(MemorySource,"u11") is None
    assert len(items(env))==1
    env[3].current += timedelta(seconds=5)
    drain(env)
    assert evidence_model.calls[1] == evidence_model.calls[2]
    assert sorted(m["content"] for m in items(env)) == sorted(["练习8做了8题","练习8漏看条件","练习11漏看条件"])
    with env[2].transaction() as db:
        assert get_entity(db,"memory_cursor","S1","S1")["processed"] == 20
        assert len(list(db.scalars(select(MemorySource)))) == 20


def test_batch_overlap_tail(env):
    model = setup_model(env)
    for i in range(9):
        send(env,TEXT if not i else f"请讲解函数{i}",f"message-{i}")
    drain(env)
    assert not model.batches
    send(env,"请讲解函数9","message-9")
    drain(env)
    assert len(items(env))==3 and len(model.batches)==1
    first = model.batches[0]
    assert len(first["batch"])==10 and not first["overlap"] and not first["existing"]
    assert all(t["assistant"]["content"]=="收到。" for t in first["batch"])
    send(env,TEXT,"message-10")
    drain(env)
    assert len(model.batches)==1
    env[3].current += timedelta(hours=23, minutes=59)
    drain(env)
    assert len(model.batches)==1
    env[3].current += timedelta(minutes=1)
    drain(env)
    second = model.batches[1]
    assert first["batch"][-3:]==second["overlap"] and len(second["batch"])==1
    assert "解函数题时漏掉了定义域" in [m["content"] for m in second["existing"]]
    assert len(items(env))==4


def test_rollback_and_retry(env,monkeypatch):
    model = setup_model(env,1)
    def crash(job):
        if job.task_type=="memory_batch":
            raise RuntimeError()
    class Fault:
        before_worker_commit = staticmethod(crash)
    services = env[0].state.worker.services
    send(env,TEXT,"retry-msg")
    with monkeypatch.context() as m:
        m.setattr(services,"faults",Fault(),raising=False)
        assert any(r.get("error")=="RuntimeError" for r in drain(env))
    with env[2].transaction() as db:
        assert get_entity(db,"memory_cursor","S1","S1")["processed"]==0
    assert not items(env)
    env[3].current += timedelta(seconds=5)
    drain(env)
    assert len(items(env))==3 and len(model.batches)==2
    with env[2].transaction() as db:
        assert get_entity(db,"memory_cursor","S1","S1")["processed"]==1

def test_context_and_owner_management(env):
    model = setup_model(env)
    client = env[1]
    msg = send(env,TEXT,"context-1")
    response = client.post("/api/memories/extractions", json=dict(message_ids=[msg["message_id"]],idempotency_key="early"))
    assert response.status_code==200, response.text
    drain(env)
    with env[2].transaction() as db:
        put_entity(db,"session","NEXT",dict(session_id="NEXT",student_id="S1",active_execution_id=None),"S1")
    send(env,"简短回答 函数练习","context-2","NEXT")
    context, tools = model.answers[-1]
    block = context[1]["content"]
    # With vectors disabled only positive BM25 matches are included.
    assert "长期偏好简短回答" in block and "解函数题时漏掉了定义域" in block
    assert "出题时不要附答案" not in block
    send(env, "出题时不要附答案", "explicit-match", "NEXT")
    match = model.answers[-1][0][1]["content"]
    assert "出题时不要附答案" in match and '"scenarios":["exercise"]' in match
    assert "search_memory" not in str(tools)
    send(env,"讲讲函数","context-3","NEXT")
    assert "出题时不要附答案" not in model.answers[-1][0][1]["content"]
    mid = next(m["memory_id"] for m in items(env) if m["layer"]=="L1")
    path = "/api/memories/"+mid
    params = dict(expected_version=1,idempotency_key="del")
    client.headers["Authorization"]="Bearer bob-token"
    assert client.delete(path,params=params).status_code>=400
    send(env,"函数练习","other-1","SES2")
    assert "长期偏好简短回答" not in str(model.answers[-1]) and not items(env)
    client.headers["Authorization"]="Bearer alice-token"
    body = dict(content="喜欢详细回答",expected_version=1,idempotency_key="correct")
    resp = client.post(path+"/corrections",json=body)
    assert resp.status_code==200, resp.text
    assert resp.json()==client.post(path+"/corrections",json=body).json()
    send(env,"详细回答","context-4","NEXT")
    block = model.answers[-1][0][1]["content"]
    assert "喜欢详细回答" in block and "长期偏好简短回答" not in block
    path = "/api/memories/"+resp.json()["replacement_id"]
    assert client.delete(path,params=params).json()["status"]=="invalidated"
    assert client.delete(path,params=params).status_code==200
    send(env,"详细回答","context-5","NEXT")
    assert "喜欢详细回答" not in str(model.answers[-1])

def test_distinct_dates_from_one_message(env):
    event = dict(layer="L3",content="算错了",source_ids=["u1"])
    a,b = put_records(env,[event|dict(event_at=date) for date in ("2026-12-01","2026-12-02")])
    assert a.memory_id!=b.memory_id


def test_arrival_during_inference(env, monkeypatch):
    model = setup_model(env,1)
    env[0].state.runtime.settings.memory_overlap_size = 0
    send(env,TEXT,"first-turn")
    original = model.complete
    async def complete(messages, tools, max_tokens):
        reply = await original(messages,tools,max_tokens)
        if "三层长期记忆提取器" in messages[0]["content"] and len(model.batches)==1:
            send(env,TEXT,"concurrent-turn")
        return reply
    monkeypatch.setattr(model,"complete",complete)
    drain(env)
    assert len(model.batches)==2 and not model.batches[1]["overlap"]
    assert len(items(env))==4
    with env[2].transaction() as db:
        state = get_entity(db,"memory_cursor","S1","S1")
        assert state==dict(processed=2,pending=[],overlap=[],job_id=None)
        assert all(j.status=="success" for j in db.scalars(select(JobRow).where(JobRow.task_type=="memory_batch")))


@pytest.mark.skipif(not os.getenv("TEST_LOCAL_BGE"),reason="set TEST_LOCAL_BGE to the offline model directory")
def test_real_local_bge(env, monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE","1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE","1")
    model = setup_model(env,1)
    cfg = env[0].state.runtime.settings
    cfg.embedding_provider, cfg.embedding_path = "local",os.environ["TEST_LOCAL_BGE"]
    send(env,TEXT,"local-1")
    drain(env)
    assert any(m["layer"]=="L3" and m["index_status"]=="ready" for m in items(env))
    send(env,"复习函数的取值限制","local-2")
    assert "漏掉了定义域" in model.answers[-1][0][1]["content"]
    with env[2].transaction() as db:
        logs = db.scalars(select(MemoryAccessLog).where(MemoryAccessLog.stage=="injected"))
        assert any(log.score_components["mode"]=="weighted_rrf"
                   and log.score_components["fallback"] is None for log in logs)

def test_migrate_existing_memory(tmp_path):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from education.bootstrap import migrate
    from education.config import ROOT

    url = "sqlite:///" + (tmp_path/"old.db").as_posix()
    cfg = Config(str(ROOT/"alembic.ini"))
    cfg.attributes["explicit_url"] = True
    cfg.set_main_option("script_location", str(ROOT/"migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg,"0006")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("""INSERT INTO entities(kind,entity_id,student_id,version,data)
                VALUES ('student','S1','S1',1,'{}')""")
            conn.exec_driver_sql("""INSERT INTO memory_items
                (memory_id,student_id,owner_kind,content,content_key,memory_type,epistemic_type,origin,
                 status,activity,scope,tags,metadata,version,index_status,observed_at,created_at,updated_at)
                VALUES ('old','S1','student','历史记录','old-key','episodic','fact','explicit',
                 'active','normal','{}','[]','{}',1,'pending',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        migrate(url)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT content,layer,scenarios,event_at FROM memory_items").one()==(
                "历史记录",None,None,None)
    finally:
        engine.dispose()

def test_all_layers_share_top_k(env,monkeypatch):
    specs = [dict(layer="L1",content=f"偏好{i}") for i in range(32)]
    specs += [dict(layer="L2",scenarios=["exercise","grading"],content="先给提示"),
              dict(layer="L2",scenarios=["planning"],content="留出周末")]
    specs += [dict(layer="L3",content=f"函数事件{i}") for i in range(8)]
    put_records(env,[s|dict(source_ids=["u1"]) for s in specs])
    reader = env[0].state.memory_reader
    reader.settings.embedding_provider = "local"
    monkeypatch.setattr(reader.retrieval.embedding,"encode",lambda texts:[[1,0]]*len(texts))
    with env[2].transaction() as db:
        prepared = reader.prepare(db, Actor("S1"), "请批改函数练习")
        pool, trace = prepared
        assert len(pool) == 5 and trace["pool_size"] == 42
        assert len({n["memory_id"] for n in pool}) == len(pool)


def test_invalid_inference_does_not_consume_batch(env,monkeypatch):
    model = setup_model(env,1)
    send(env,TEXT,"bad-json")
    async def invalid(*args):
        return ModelReply({"role":"assistant","content":"invalid"},1,1,"mock")
    with monkeypatch.context() as m:
        m.setattr(model,"complete",invalid)
        assert any(j.get("error")=="validation_failed" for j in drain(env))
    assert not items(env)
    env[3].current += timedelta(seconds=3)
    drain(env)
    assert len(items(env))==3 and len(model.batches)==1


def test_flat_ranking_boundary():
    from types import SimpleNamespace
    from education.config import Settings
    from education.memory.lifecycle import MemoryLifecycle
    from education.memory.retrieval import MemoryRetrieval

    settings = Settings(memory_enabled=True)
    services = SimpleNamespace(embedding=object())
    seen = []

    def reverse(query, docs, embedding, alpha, provider, dense_scores, trace):
        seen.append((query, docs, embedding, alpha, provider))
        return [1, 0]

    settings.memory_top_k = 1
    retrieval = MemoryRetrieval(MemoryLifecycle(None, settings), services.embedding, rank_memory=reverse)
    rows = [SimpleNamespace(layer="L3", content=value) for value in ("a", "b")]
    rows.append(SimpleNamespace(layer="L2", content="c", scenarios=["other"]))
    retrieval.eligible_items = lambda db, actor: rows
    layers, trace = retrieval.retrieve(None, "s", "query")
    assert seen == [("query", ["a", "b", "c"], services.embedding, settings.memory_alpha, "disabled")]
    assert layers == [rows[1]]
    assert trace["pool_size"] == 3


def test_l3_disabled_skips_vector_io():
    from education.memory.retrieval import rank_memory

    def unexpected():
        raise AssertionError("disabled vectors requested")

    trace = {"fallback": None}
    assert rank_memory("algebra", ["algebra", "geometry"], None, .7, "disabled", unexpected, trace) == [0]
    assert trace == {"fallback": "embedding_disabled", "mode": "keyword"}


def test_flat_rescues_cross_scene_evidence_without_widening_ownership(env):
    put_records(env, [dict(layer="L2", scenarios=["planning"], content="周末复习代数", source_ids=["u1"]),
                      dict(layer="L3", content="代数", source_ids=["u1"])])
    reader = env[0].state.memory_reader
    reader.settings.memory_top_k = 1
    with env[2].transaction() as db:
        pool, trace = reader.prepare(db, Actor("S1"), "周末复习代数")
        assert trace["fallback"] == "embedding_disabled"
        assert trace["pool_size"] == 2
        assert len(pool) == 1
        view = pool[0]
        assert view["layer"] == "L2" and view["scenarios"] == ["planning"]
        assert reader.prepare(db, Actor("S2"), "周末复习代数")[0] == []
