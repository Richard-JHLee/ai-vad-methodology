# Live bootstrap API correction

Initial PR #6 head 2cd94f0d07ec3c580a26c45947b10bc55dbe661f failed closed with HTTP 404 in run 48490582713. The repository metadata URL had an unwanted trailing slash; the same CLI API request returned 404, while the canonical URL returned repository metadata. The shared URL builder now omits the separator for an empty path. A request-level test covers repository, PR and GraphQL URLs without network calls. The initial Python 3.9/3.13 jobs passed all 49 tests (run 48490582591). The corrected source is rechecked by both GitHub matrix jobs.
