* Fix: Bound address scanning to a configurable character limit per email body
  (1,048,576 by default) and log when the scan is incomplete. Skip invalid URLs
  and continue extracting domains, IP addresses, and hashes.
