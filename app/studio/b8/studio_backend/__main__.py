import uvicorn
from .app import create_app

if __name__ == "__main__":
    # Developer wiring only. Do not expose publicly or change host until production auth is integrated.
    uvicorn.run(create_app(),host="127.0.0.1",port=8765,access_log=False)
