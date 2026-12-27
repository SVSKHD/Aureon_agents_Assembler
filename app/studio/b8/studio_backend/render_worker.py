import argparse,time
from .core import Settings, Store
from .rendering import RenderService, RenderConfig, RenderWorker
def main():
    p=argparse.ArgumentParser(description="Local development FFmpeg frame-edit worker; not native compositor.")
    p.add_argument("--once",action="store_true");a=p.parse_args()
    s=RenderService(Store(Settings.from_env()),RenderConfig.from_env())
    if not s.cfg.available:p.error("Local renderer disabled or no ffmpeg/ffprobe.")
    w=RenderWorker(s)
    if a.once:w.run_once();return
    while True:
        if not w.run_once():time.sleep(1)
if __name__=="__main__":main()
