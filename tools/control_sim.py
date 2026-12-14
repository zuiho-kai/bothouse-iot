"""Run the device service and one simulated board without loading a config or connecting to a bridge."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from bothouse_iot.app import App
from bothouse_iot.config import Board, Config
from fake_board import FakeXiaozhi


async def run(args: argparse.Namespace) -> None:
    board = Board(device="02:00:00:00:00:01", role=args.role, project="sim", name=args.role,
                  control_owner=args.owner_id)
    address = args.socket.absolute()
    config = Config(path=address.parent / "sim.toml", listen="127.0.0.1", port=0,
                    boards=[board], control_socket=address)
    app = App(config, log=lambda message: print(message, file=sys.stderr, flush=True))
    fake = None
    try:
        await app.start_devices()
        if args.mode != "offline":
            fake = FakeXiaozhi(f"http://127.0.0.1:{app.xz.port}/xiaozhi/ota/", device=board.device)
            fake.ignore_volume_write = args.mode == "mismatch"
            fake.mcp_answer = args.mode != "silent"
            await fake.connect()
        print(json.dumps({"simulated": True, "socket": str(address), "role": board.role,
                          "mode": args.mode}), flush=True)
        await asyncio.Event().wait()
    finally:
        if fake:
            await fake.close()
        await app.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--owner-id", required=True)
    parser.add_argument("--role", default="demo")
    parser.add_argument("--mode", choices=("online", "offline", "silent", "mismatch"), default="online")
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
