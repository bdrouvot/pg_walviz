from setuptools import find_packages, setup

from pg_walviz import __version__


setup(
    name="pg-walviz",
    version=__version__.replace("-beta.", "b"),
    description="Read-only PostgreSQL WAL segment visualizer",
    license="GPL-2.0-or-later",
    classifiers=[
        "License :: OSI Approved :: GNU General Public License v2 or later (GPLv2+)"
    ],
    packages=find_packages(),
    package_data={"pg_walviz": ["viewer/*"]},
    scripts=["bin/pg_walviz"],
    python_requires=">=3.7",
)
