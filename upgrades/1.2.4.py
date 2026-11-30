"""VISP 1.2.4 — close the Shibboleth SP's /Artifact/SOAP endpoint.

The only change is mounts/apache/saml/protocols.xml, a single bind-mounted
file. A bind-mounted file stays pinned to the copy that was there when the
container started; checking out the release replaces it with a new file,
and the quadlets are unchanged, so converge would leave apache running on
the old copy. Restart apache so shibd reads the new protocols.xml.
"""

from vispctl.upgrade import Step

SUMMARY = "Shibboleth: close /Artifact/SOAP (restarts apache)"

MIN_FROM = None


def _restart_apache(ctx):
    if not ctx.is_running("apache"):
        ctx.info("apache is not running; it reads the new protocols.xml when it starts")
        return
    ctx.restart("apache")


STEPS: list[Step] = [
    Step(
        "restart-apache-protocols",
        "Restart apache so shibd reads the new protocols.xml",
        run=_restart_apache,
        phase="post_apply",
    ),
]
