"""Independent monitoring/maintenance for the separated deployment."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __name__ == '__main__':
    from email_system import create_app
    from email_system.monitor import start_monitor
    app = create_app({'START_WORKER': False, 'QUEUE_BACKEND': 'celery'})
    stop = start_monitor(app)
    try:
        while not stop.wait(60):
            pass
    except KeyboardInterrupt:
        stop.set()
