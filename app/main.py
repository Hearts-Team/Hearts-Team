from fastapi import FastAPI

app = FastAPI(title="Hearts")


@app.get("/health")
async def health() -> dict[str, str]:
    """API 프로세스가 요청에 응답하는지 확인한다."""
    return {"status": "ok"}
