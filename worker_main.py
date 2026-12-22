import asyncio
import argparse
from education.startup import build_components


async def main(once=False):
    worker = build_components().worker()
    print("Education Worker 已启动")
    if once:
        outcomes = await worker.drain()
        print("处理后台任务：", len(outcomes))
        return
    while True:
        if await worker.run_one() is None: await asyncio.sleep(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="有界处理当前可领取任务后退出")
    asyncio.run(main(parser.parse_args().once))
