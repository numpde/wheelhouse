# Wheelhouse 0.3.2

Malformed optional Requires-Python hints on package-index entries no longer abort otherwise valid resolution. The generated index omits those malformed hints, while the selected wheel's verified Core Metadata still owns interpreter compatibility. Valid lower, upper and excluded-version bounds apply to both cached and uncached candidates before resolution; incompatible selected metadata cannot replace an existing lock.

The existing Tool image carries both declared resolver versions, uv 0.10.0 and 0.13.6. Its ordinary unit and publication qualification lanes run the same artifact suite against each binary. Focused unit selection uses the existing TEST_PATTERN setting.

The Tool qualification identity probe uses its captured hub inputs. Package source, hash and acquisition requirements are unchanged.
