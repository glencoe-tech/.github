def run(task: str) -> bool:
    try:
        return bool(task.strip())
    except Exception:
        return False
