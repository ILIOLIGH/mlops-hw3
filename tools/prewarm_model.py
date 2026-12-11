import json
import os
import time
from urllib.request import Request, urlopen

from nimbus.model import base_url, configuration


def main():
    config = configuration(os.environ.get("NIMBUS_CONFIG", "baseline"))
    request = Request(
        f"{base_url()}/api/generate",
        data=json.dumps({
            "model": config["model"],
            "stream": False,
            "keep_alive": "10m",
            "options": {"num_ctx": config["model_context"], "num_thread": config["model_threads"]},
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    start = time.monotonic()
    with urlopen(request, timeout=120) as response:
        result = json.load(response)
    if not result.get("done"):
        raise SystemExit("Ollama не подтвердила загрузку модели.")
    print(json.dumps({"prewarmed_model": config["model"],
                      "duration_seconds": round(time.monotonic() - start, 3)}))


if __name__ == "__main__":
    main()
