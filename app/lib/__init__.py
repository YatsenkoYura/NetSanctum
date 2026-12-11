"""Libraries several modules share.

Unlike ``app.core``, a library here may know about a particular outside service,
and it is only installed with the modules that need it. The core never imports
from this package.
"""
