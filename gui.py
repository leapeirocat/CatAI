import threading, time
import uvicorn
import webview
from app import app

PORT = 8091

def serve():
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")

if __name__ == "__main__":
    threading.Thread(target=serve, daemon=True).start()
    time.sleep(0.5)
    webview.create_window("CatAI", f"http://127.0.0.1:{PORT}/", width=1200, height=800)
    webview.start()