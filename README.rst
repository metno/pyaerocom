==========
pyaerocom 
==========

|logo|


|CI| |Docs| |Coverage| |DOI|

**Website and Documentation:** https://pyaerocom.readthedocs.io/en/latest/

**Installation:** https://pyaerocom.readthedocs.io/en/latest/install.html  

**Tutorials:** https://pyaerocom.readthedocs.io/en/latest/pyaerocom-tutorials/index.html

**AeroCom:** https://aerocom.met.no

**AeroVal** evaluation portal: https://aeroval.met.no/

**S3/Zarr:** Install the ``s3`` extra for remote stores. The
``pyaerocom.io.bucket_access`` context scopes credentials and endpoint settings
to selected stores. Ceph ``tenant:bucket`` names remain supported when Zarr
clones a filesystem or its client refreshes; ordinary AWS validation is unchanged.
``ReadMscwCtm`` also accepts an exact selected Zarr store and uses these same
task-scoped options rather than listing an entire bucket.
It honors ``flex_ts_type``: monthly evaluation can read selected daily EMEP
stores, preserving their source frequency for downstream colocation resampling.
Strict frequency requests fail explicitly when unavailable.

.. |logo| image:: docs/pyaerocom_logo.png
  :width: 30%

.. |CI| image:: https://github.com/metno/pyaerocom/workflows/CI/badge.svg
    :target: https://github.com/metno/pyaerocom/actions

.. |Docs| image:: https://readthedocs.org/projects/pyaerocom/badge/?version=latest
 :target: https://pyaerocom.readthedocs.io/en/latest/?badge=latest
 :alt: Documentation Status

.. |Coverage| image:: https://codecov.io/gh/metno/pyaerocom/branch/main-dev/graph/badge.svg?token=A0AdX8YciZ
    :target: https://codecov.io/gh/metno/pyaerocom

.. |DOI| image:: https://zenodo.org/badge/DOI/10.5281/zenodo.20049601.svg
  :target: https://doi.org/10.5281/zenodo.20049601