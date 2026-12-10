"""gunicorn settings that ship with each release.

gunicorn reads ./gunicorn.conf.py from its working directory, which on the server is the live
release (deploy/server_setup.sh), so these change through CI and roll back with the release. The
systemd command line still sets workers, threads, timeout and bind, and wins over anything here.
"""
import log_levels
import logging_setup

# One line per request on stdout, which systemd sends to the journal with everything else.
# The path is logged without its query string, and the Referer header not at all, because
# /system/auth/callback?code=... carries the Cognito sign-in code. The first field is the
# client address Caddy forwards (gunicorn itself only sees 127.0.0.1). The line is written after
# the app runs, when wsgi.py's dispatcher has moved /system or /tester from PATH_INFO into
# SCRIPT_NAME, so the full path is the two put back together.
accesslog = "-"
access_log_format = '%({x-forwarded-for}i)s "%(m)s %({script_name}e)s%(U)s" %(s)s %(B)s %(M)sms'


def post_worker_init(worker):
    # In the worker, after the app is loaded: the process that handles requests. Then levels can
    # change from SSM while it runs (log_levels.py)
    logging_setup.configure()
    log_levels.start()
