import threading


LOCAL_MODEL_SEMAPHORE = threading.BoundedSemaphore(1)
