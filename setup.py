"""
Setup configuration for workflows-cdk package.
"""

from setuptools import find_packages, setup


setup(
    name="workflows_cdk",
    version="0.1.0",
    description="A CDK for developing Stacksync Workflows Connectors",
    author="Stacksync",
    author_email="oliviero@stacksync.com",
    install_requires=[
        # Core dependencies
        "flask>=3.1,<3.2",
        "werkzeug>=3.1,<3.2",
        "pyopenssl>=26",
        "flask-cors>=6,<7",
        "python-dotenv>=1.0.0",
        "gunicorn==23.0.0",
        "sentry-sdk[Flask]>=2.44.0,<3.0.0",
        "pydantic>=2.0.0",
        "pyyaml>=6.0.0",
        "authlib"
    ],
    python_requires=">=3.10",
    packages=find_packages(where="src"),
    package_dir={"": "src"},
    include_package_data=True,
)
