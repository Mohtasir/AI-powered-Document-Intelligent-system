# Run on Windows (5 steps)
1. Install **Python 3.11+** (tick "Add to PATH") from python.org.
2. Install **Tesseract OCR** (needed for scanned PDFs/images): https://github.com/UB-Mannheim/tesseract/wiki — keep the default path
   `C:\Program Files\Tesseract-OCR` and add it to PATH.
3. Open a terminal in the project folder:
   ```
   cd backend
   pip install -r requirements.txt
   ```
4. Start the server (this also serves the web page):
   ```
   python -m app.api.app
   ```
5. Open **http://localhost:8000** in the browser.  
   Do NOT open `frontend/index.html` or use VS Code "Live Server" (port 5500) - the page is blank without the backend.

Legacy `.xls` testing files need LibreOffice only for regenerating the dataset, not for running the app.

## If pip fails on a pinned version
Use `pip install -r requirements.txt` (flexible ranges). `requirements.lock.txt` holds the exact versions I tested on Linux and may not exist for Windows.
If `python -m app.api.app` says Tesseract not found, install it (step 2) and reopen the terminal.
