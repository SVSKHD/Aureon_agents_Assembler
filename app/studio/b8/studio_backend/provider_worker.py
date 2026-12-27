"""Explicitly launched provider worker, never inside the API web process."""
import argparse,time
from .core import Settings, Store
from .providers import ProviderService,ProviderConfig,ProviderWorker

def main():
    p=argparse.ArgumentParser(description="Studio B3 provider worker (local development).")
    p.add_argument("--once",action="store_true")
    args=p.parse_args()
    cfg=ProviderConfig.from_env()
    if not any(cfg.available(k) for k in ("voice","image")):
        p.error("Provider bridge disabled or unverified.")
    w=ProviderWorker(ProviderService(Store(Settings.from_env()),cfg))
    if args.once:w.run_once();return
    while True:
        if not w.run_once():time.sleep(1)
if __name__=="__main__":main()
