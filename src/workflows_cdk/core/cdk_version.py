from importlib.metadata import version

# importlib.metadata and not pkg_resources: Python 3.12 no longer installs setuptools, which provides it, by default
CDK_VERSION = version("workflows-cdk")
