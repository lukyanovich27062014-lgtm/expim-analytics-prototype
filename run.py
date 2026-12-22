"""Запуск прототипа: python3 run.py [--port 8000] [--reset]"""
import argparse

from app import db
from app.server import main

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="EXPIM — прототип управленческой аналитики")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--reset", action="store_true", help="пересоздать БД из тестовых данных")
    args = ap.parse_args()
    if args.reset and db.DEFAULT_DB.exists():
        db.DEFAULT_DB.unlink()
    main(args.host, args.port)
