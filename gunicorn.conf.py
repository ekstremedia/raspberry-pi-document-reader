# Gunicorn config for Pi Document Reader.
# workers MUST stay 1: the OCR job queue and SSE event broker live
# in-process. gthread handles the UI and long-lived SSE connections.
bind = "127.0.0.1:5000"
workers = 1
worker_class = "gthread"
threads = 16
timeout = 120
keepalive = 5
accesslog = "-"
errorlog = "-"
