"""Operator-only CLI: import verified account mappings or process one due intent."""
import argparse,json
from pathlib import Path
from .core import Store,Settings
from .publishing import Publishing,PublishWorker,VerifiedAccount,PublishBridge
from .instagram import Instagram,RoutedBridge
def main():
    p=argparse.ArgumentParser()
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument("--once",action="store_true")
    group.add_argument("--register-account",type=Path)
    group.add_argument("--recover-interrupted")
    p.add_argument("--confirm-worker-stopped",action="store_true")
    p.add_argument("--brand")
    a=p.parse_args()
    service=Publishing(Store(Settings.from_env()))
    instagram=Instagram(service.store,service)
    if a.register_account:
        if not a.brand:p.error("--brand required")
        service.register_verified_account(a.brand,VerifiedAccount.model_validate_json(a.register_account.read_text()))
        print("Trusted account mapping registered. No OAuth or upload performed.")
    elif a.recover_interrupted:
        if not a.brand or not a.confirm_worker_stopped:p.error("--brand and --confirm-worker-stopped required")
        print(json.dumps(service.recover_interrupted(a.brand,a.recover_interrupted)))
    else:print(json.dumps({"processed":PublishWorker(service,RoutedBridge(instagram,PublishBridge(service.cfg))).run_once(),"bridgeEnabled":service.available}))
if __name__=="__main__":main()
