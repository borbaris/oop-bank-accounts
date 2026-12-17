"""Точка входа CLI: python crawler.py --urls https://example.com --max-pages 100 --output results.json

То же самое: python -m crawler --urls ...
"""

from crawler.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
