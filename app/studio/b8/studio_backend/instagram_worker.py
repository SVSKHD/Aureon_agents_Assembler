"""Run once per day from the existing Aureon scheduler; do not install another cron."""
import json
from .core import Store,Settings
from .publishing import Publishing
from .instagram import Instagram
def main():
    s=Store(Settings.from_env())
    print(json.dumps(Instagram(s,Publishing(s)).refresh_due()))
if __name__=="__main__":main()
