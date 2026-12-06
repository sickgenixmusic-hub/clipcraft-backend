
import os

# FFmpeg path
ffmpeg_path = r"C:\Users\bhave\Downloads\ffmpeg-2026-11-11-git-23c4540053-essentials_build\ffmpeg-2026-11-11-git-23c4540053-essentials_build\bin"

os.environ["PATH"] = ffmpeg_path + os.pathsep + os.environ["PATH"]

from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)

response = client.post(
    "/api/process-video",
    json={
        "url": "https://youtu.be/k3g_WjLCsXM?si=LQdFxorv1VmcfvQt"
    }
)

print("Status Code:", response.status_code)
print("Response JSON:", response.json())
