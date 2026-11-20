#!/usr/bin/env python
"""Setup file and install script SciLife python scripts."""

import inspect
import subprocess
import sys

from setuptools import find_packages, setup
from setuptools.command.install import install

try:
    with open("requirements.txt") as f:
        install_requires = [x.strip() for x in f.readlines()]
except OSError:
    install_requires = []

NO_DEPS_REQUIREMENTS = "requirements_no_deps.txt"


class InstallWithNoDepsRequirements(install):
    """Also installs requirements_no_deps.txt, without their dependencies."""

    def run(self):
        # Older setuptools installs install_requires only when install.run is
        # called straight from setup.py, which this override would hide.
        do_egg_install = getattr(self, "do_egg_install", None)
        if (
            do_egg_install is not None
            and not self.root
            and self._called_from_setup(inspect.currentframe())
        ):
            do_egg_install()
        else:
            super().run()

        # Not when the package is only staged in a directory, as for a wheel
        if not self.root:
            subprocess.check_call(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-deps",
                    "-r",
                    NO_DEPS_REQUIREMENTS,
                ]
            )


setup(
    name="status",
    author="Science For Life Laboratory",
    author_email="genomics_support@scilifelab.se",
    description="Webapp for keeping track of metadata status at SciLifeLab",
    license="MIT",
    scripts=["status_app.py", "scripts/update_suggestion_box"],
    install_requires=install_requires,
    packages=find_packages(),
    cmdclass={"install": InstallWithNoDepsRequirements},
)
