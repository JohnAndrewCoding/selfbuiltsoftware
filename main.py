from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <html>
      <body style="font-family: sans-serif; text-align: center; padding: 60px;">
        <h1>Self-Built Software</h1>
        <p>Live on selfbuiltsoftware.com — College Football Pick'em, Stats & AI coming soon.</p>
      </body>
    </html>
    """
