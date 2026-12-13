"""TheLastArrow OS command entry point."""

import os

from dotenv import load_dotenv


load_dotenv()


def run_mock_topic():
    from thelastarrow.agents import run_mock_topic

    result = run_mock_topic()
    print(
        "TheLastArrow mock trace:",
        result.model_dump(mode="json")
        if hasattr(result, "model_dump")
        else {
            "run_id": str(result.run_id),
            "claims": len(result.claims),
            "production_scenes": len(result.production.scenes),
            "titles": len(result.growth.titles),
            "thumbnails": len(result.growth.thumbnails),
            "guardian": result.guardian_report.status.value,
            "traces": [
                {
                    "step": trace.step.value,
                    "attempt": trace.attempt,
                    "status": trace.status.value,
                }
                for trace in result.traces
            ],
        },
    )


def run_api():
    import uvicorn

    from thelastarrow.api import create_app

    uvicorn.run(
        create_app(),
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
    )


if __name__ == "__main__":
    import sys

    command = sys.argv[1] if len(sys.argv) > 1 else "mock"
    if command == "api":
        run_api()
    elif command == "mock":
        run_mock_topic()
    else:
        raise SystemExit("usage: python main.py [mock|api]")
