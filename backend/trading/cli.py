import argparse
import getpass
import logging
import sys

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trading import scheduler
from trading.auth.service import create_user
from trading.autorun import runner as strategies
from trading.backtest import service as backtests
from trading.copilot import service as copilot
from trading.core import migrate
from trading.core.db import get_engine
from trading.fundamentals import service as fundamentals
from trading.instruments.models import Market
from trading.instruments.sync import SyncAlreadyRunning, sync_market
from trading.lab import live as lab_live
from trading.lab import service as lab
from trading.lab import writer
from trading.market_data import collector, feed
from trading.oi import watcher as oi_watcher
from trading.orders import service as orders
from trading.orders.models import AccountKind
from trading.sandbox import server as sandbox_server
from trading.scanner import service as scanner
from trading.signals import worker as signals
from trading.simulator import service as simulator


def _create_user(email: str) -> int:
    password = getpass.getpass("Password (at least 12 characters): ")
    if getpass.getpass("Repeat password: ") != password:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    try:
        with Session(get_engine()) as session:
            uri = create_user(session, email, password)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except IntegrityError:
        print("A user with that email already exists.", file=sys.stderr)
        return 1
    secret = uri.partition("secret=")[2].partition("&")[0]
    print("User created. Add this to your authenticator app now; it is not shown again.")
    print(f"  Setup key: {secret}\n  Link:      {uri}")
    return 0


def _sync(markets: list[Market]) -> int:
    ok = True
    for market in markets:
        try:
            run = sync_market(get_engine(), market)
        except SyncAlreadyRunning:
            print("A sync is already running.", file=sys.stderr)
            return 1
        print(f"{market}: {run.status} {run.stats} {run.error or ''}")
        ok = ok and run.status == "ok"
    return 0 if ok else 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="trading")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="bring the database up to date")
    user = commands.add_parser("create-user", help="add someone who can sign in")
    user.add_argument("email")
    sync = commands.add_parser("sync-instruments", help="refresh the instrument master now")
    sync.add_argument("market", nargs="*", type=Market, default=list(Market))
    commands.add_parser("scheduler", help="run timed jobs until stopped")
    commands.add_parser("feed", help="stream live prices until stopped")
    commands.add_parser("scanner", help="run scans and send alerts until stopped")
    commands.add_parser("fundamentals", help="download company figures until stopped")
    commands.add_parser("collector", help="fetch option chains and past candles until stopped")

    worker = commands.add_parser("order-worker", help="place orders for one kind of account")
    worker.add_argument("kind", type=AccountKind, choices=list(AccountKind))
    commands.add_parser("risk-monitor", help="watch open trades and enforce limits until stopped")

    commands.add_parser("backtester", help="run backtests until stopped")
    commands.add_parser("simulator", help="download prices for the simulator until stopped")
    commands.add_parser("strategy-runner", help="trade strategies until stopped")
    commands.add_parser("oi-watcher", help="tell about open interest signals until stopped")
    commands.add_parser("signal-worker", help="act on TradingView alerts until stopped")

    sandbox = commands.add_parser("sandbox", help="run strategy code, in a sealed container")
    sandbox.add_argument("socket")
    commands.add_parser("lab", help="test strategies written in code until stopped")
    commands.add_parser("ai-writer", help="let the AI write strategies until stopped")
    commands.add_parser("copilot", help="answer questions to the co-pilot until stopped")
    commands.add_parser("lab-runner", help="trade strategies written in code until stopped")

    args = parser.parse_args()
    if args.command == "migrate":
        return migrate.main()
    if args.command == "create-user":
        return _create_user(args.email)
    if args.command == "sync-instruments":
        return _sync(args.market)
    if args.command == "feed":
        feed.main(get_engine())
    elif args.command == "collector":
        collector.main(get_engine())
    elif args.command == "order-worker":
        orders.run_worker(get_engine(), args.kind)
    elif args.command == "risk-monitor":
        orders.run_monitor(get_engine())
    elif args.command == "scanner":
        scanner.main(get_engine())
    elif args.command == "fundamentals":
        fundamentals.main(get_engine())
    elif args.command == "backtester":
        backtests.main(get_engine())
    elif args.command == "simulator":
        simulator.main(get_engine())
    elif args.command == "signal-worker":
        signals.main(get_engine())
    elif args.command == "sandbox":
        sandbox_server.main(args.socket)
    elif args.command == "lab":
        lab.main(get_engine())
    elif args.command == "ai-writer":
        writer.main(get_engine())
    elif args.command == "copilot":
        copilot.main(get_engine())
    elif args.command == "lab-runner":
        lab_live.main(get_engine())
    elif args.command == "oi-watcher":
        oi_watcher.main(get_engine())
    elif args.command == "strategy-runner":
        strategies.main(get_engine())
    else:
        scheduler.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
