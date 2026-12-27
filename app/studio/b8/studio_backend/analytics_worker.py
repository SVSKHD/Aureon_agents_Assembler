"""One-shot worker for the existing scheduler; no cron or external services installed."""
import argparse,json
from .core import Store,Settings
from .publishing import Publishing
from .analytics import Analytics,AnalyticsWorker
def main():
    p=argparse.ArgumentParser()
    g=p.add_mutually_exclusive_group(required=True);g.add_argument("--once",action="store_true");g.add_argument("--last-week",action="store_true")
    a=p.parse_args();store=Store(Settings.from_env());s=Analytics(store,Publishing(store))
    if a.once:print(json.dumps(AnalyticsWorker(s).run_once()))
    else:print(json.dumps([s.last_week(b) for b in sorted(store.settings.brands)]))
if __name__=="__main__":main()
