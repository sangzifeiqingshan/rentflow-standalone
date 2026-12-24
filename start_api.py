"""Local FastAPI launcher. Mail delivery requires separately managed workers."""
if __name__ == '__main__':
    import uvicorn
    uvicorn.run('asgi:create_app', factory=True, host='127.0.0.1', port=8010)
