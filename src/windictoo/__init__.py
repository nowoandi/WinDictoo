"""WinDictoo — локальный голосовой ввод для Windows."""

import os

# numpy's linear algebra library sets aside 32 MB for every processor thread
# the moment numpy is imported: 749 MB on a 32-thread machine, for matrix
# products this app does not make (measured 27.12.2026). One thread needs 10 MB.
# Here because it has to be set before the first `import numpy` anywhere.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

__version__ = "1.10.1"
