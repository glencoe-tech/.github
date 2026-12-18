"""Imports a package the environment does not hold, so nothing typed against it is checked."""

import gecq_no_such_package

VALUE: int = gecq_no_such_package.count()
