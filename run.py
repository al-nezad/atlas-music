r"""Atlas Music launcher. Usage: .venv\Scripts\pythonw.exe run.py  (or "Start Atlas Music.bat")."""
import os
import sys

os.environ.setdefault('OPENBLAS_NUM_THREADS', '2')   # before numpy loads anywhere (see app/main.py)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.main import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
