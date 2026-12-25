# Asking for Backblaze's installer again, from the web page.
#
# The installer opens by itself while nobody has signed in, but only at the start
# of the container: once it was closed, only a restart brought it back. This
# leaves a request that startapp.sh finds within a few seconds. Nothing is
# started or stopped here, and startapp.sh checks for itself that nobody has
# signed in before it acts.
#
# It is not one of bbtools.TOOLS, because those can be run through /api/v1 too.

import os, stat

import bbdata

REQUEST = "/tmp/.bb-installer-request"     # the same name is in startapp.sh


def refusal(stage):
    """Why the installer is not run at this stage, or None when it can be."""
    return {"signed_in": "Backblaze is already signed in, so the installer is not run again.",
            "sign_in": "The installer is already open. Sign in on the desktop tab."}.get(stage)


def ask():
    """(accepted, sentence for the page). OSError when the request cannot be left."""
    stage = bbdata.setup_state()["stage"]
    no = refusal(stage)
    if no:
        return False, no
    _leave()
    if stage == "installing":
        return True, "Asked. A download that is waiting to be tried again starts within a few seconds."
    return True, "Asked. The installer is downloaded again and then opens on the desktop tab."


def _leave():
    # Others can write to /tmp, so this only ever makes a new file. A request of
    # this service's that is still waiting will do. Anything else is in the way:
    # it is removed by its name, which leaves what a link points to alone.
    for _ in range(2):
        try:
            os.close(os.open(REQUEST, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
            return
        except FileExistsError:
            pass
        try:
            st = os.lstat(REQUEST)
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid():
                return
            os.unlink(REQUEST)
        except FileNotFoundError:
            pass            # startapp.sh has just taken it
    raise OSError("the request could not be left in " + os.path.dirname(REQUEST))
