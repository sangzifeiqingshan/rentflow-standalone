"""Database/admin CLI independent of an HTTP framework."""
if __name__ == '__main__':
    from email_system import create_app
    runtime=create_app({'START_WORKER':False,'QUEUE_BACKEND':'celery'})
    with runtime.context():
        runtime.cli()
