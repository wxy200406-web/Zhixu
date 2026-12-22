"""Reserve before network I/O; unknown/abandoned requests keep their whole allowance."""
from sqlalchemy import select, text

from education.core.types import DomainError, uid
from education.infrastructure.database import BudgetAccount, BudgetReceipt, Database


class UsageBudget:
    def __init__(self, settings):
        self.database = Database(settings.budget_database_url or settings.database_url)
        self.account_id = settings.budget_account
        self.token_limit, self.call_limit = settings.total_token_limit, settings.total_call_limit
        if self.token_limit <= 0 or self.call_limit <= 0 or not self.account_id:
            raise ValueError("A total budget requires positive token and call limits and an account ID")

    def _lock(self, db):
        if db.bind.dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        db.execute(text("INSERT INTO model_budget_accounts "
            "(account_id, token_limit, call_limit, calls, used_tokens, reserved_tokens) "
            "VALUES (:id, :tokens, :calls, 0, 0, 0) ON CONFLICT (account_id) DO NOTHING"),
            {"id": self.account_id, "tokens": self.token_limit, "calls": self.call_limit})
        account = db.scalar(select(BudgetAccount).where(BudgetAccount.account_id == self.account_id).with_for_update())
        if (account.token_limit, account.call_limit) != (self.token_limit, self.call_limit):
            raise DomainError("budget_exhausted", "总预算配置与已有账户不一致，未增加或重置预算")
        return account

    def reserve(self, input_bound, output_limit):
        with self.database.transaction() as db:
            account = self._lock(db)
            remaining = account.token_limit - account.used_tokens - account.reserved_tokens
            output = min(output_limit, remaining - input_bound)
            if account.calls >= account.call_limit or output < 1:
                raise DomainError("budget_exhausted", "本轮累计模型调用/token 预算已耗尽")
            receipt_id, reservation = uid("usage"), input_bound + output
            account.calls += 1
            account.reserved_tokens += reservation
            db.add(BudgetReceipt(receipt_id=receipt_id, account_id=self.account_id,
                reserved_tokens=reservation, status="reserved"))
            return receipt_id, output

    def settle(self, receipt_id, input_tokens=None, output_tokens=None):
        with self.database.transaction() as db:
            account = self._lock(db)
            receipt = db.get(BudgetReceipt, receipt_id)
            if receipt.status != "reserved":
                return
            known = all(type(v) is int and v >= 0 for v in (input_tokens, output_tokens))
            charged = input_tokens + output_tokens if known else receipt.reserved_tokens
            account.reserved_tokens -= receipt.reserved_tokens
            account.used_tokens += charged
            receipt.status = "known" if known else "unknown"
            if known:
                receipt.input_tokens, receipt.output_tokens = input_tokens, output_tokens
            if charged > receipt.reserved_tokens:
                # A provider violating the conservative bound blocks subsequent requests.
                account.used_tokens = max(account.used_tokens, account.token_limit)

    def snapshot(self):
        with self.database.transaction() as db:
            account = self._lock(db)
            return {"account": self.account_id, "token_limit": account.token_limit,
                "call_limit": account.call_limit, "calls": account.calls,
                "used_tokens": account.used_tokens, "reserved_tokens": account.reserved_tokens,
                "remaining_tokens": max(0, account.token_limit - account.used_tokens - account.reserved_tokens)}
