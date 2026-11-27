"""Download the two model/tokenizer pairs. Run from any directory."""
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1] / "models"
MODELS = {"encoder": "sentence-transformers/all-MiniLM-L6-v2",
          "reranker": "cross-encoder/ms-marco-MiniLM-L-6-v2"}


def main():
    for directory, repo in MODELS.items():
        folder = ROOT / directory
        folder.mkdir(parents=True, exist_ok=True)
        for resource in ("onnx/model.onnx", "tokenizer.json"):
            destination = folder / Path(resource).name
            url = f"https://huggingface.co/{repo}/resolve/main/{resource}"
            with NamedTemporaryFile(dir=folder, suffix=".part", delete=False) as tmp:
                part = Path(tmp.name)
                try:
                    with urlopen(url, timeout=90) as response:
                        shutil.copyfileobj(response, tmp)
                        size = response.headers.get("Content-Length")
                    if not tmp.tell() or (size and tmp.tell() != int(size)):
                        raise OSError(f"Incomplete download for {destination.name}")
                    tmp.close()
                    part.replace(destination)
                finally:
                    part.unlink(missing_ok=True)
            print(destination)


if __name__ == "__main__":
    main()
