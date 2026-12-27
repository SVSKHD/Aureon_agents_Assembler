"""Explicit operator actions, never exposed as public HTTP destructive routes."""
import argparse,json
from .core import Store,Settings
from .publishing import Publishing
from .rendering import RenderService
from .retention import Retention
def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["quarantine","purge"]);p.add_argument("--plan",required=True);p.add_argument("--fingerprint",required=True)
    p.add_argument("--confirm-local-media",action="store_true",required=True)
    a=p.parse_args()
    store=Store(Settings.from_env());RenderService(store);s=Retention(store,Publishing(store))
    print(json.dumps(getattr(s,a.action)(a.plan,a.fingerprint)))
if __name__=="__main__":main()
