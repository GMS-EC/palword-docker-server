import os
import tempfile
from pathlib import Path


def atomic_write_text(file_path: Path, content: str, encoding: str = "utf-8") -> None:
    """Escribe un archivo de texto atómicamente para prevenir corrupción."""
    file_path = Path(file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        dir=file_path.parent,
        prefix=".tmp_",
        delete=False,
        encoding=encoding,
    ) as tf:
        tf.write(content)
        temp_name = tf.name
    try:
        os.replace(temp_name, file_path)
    except Exception:
        if os.path.exists(temp_name):
            try:
                os.remove(temp_name)
            except OSError:
                pass
        raise
