# PR/package checks are unit and contract only. Full owner tests remain scheduled.
test_selection=(-m 'not integration')
default_scope=unit
if [[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_EVENT_NAME:-}" == schedule && "${GITHUB_REF:-}" == refs/heads/main && "${NIGHTLY_SUITE:-}" == plane-owner ]]; then
  default_scope=integration
fi
case "${HYPERMESH_TEST_SCOPE:-$default_scope}" in
  unit) ;;
  integration)
    if [[ "${GITHUB_ACTIONS:-}" != true || "${GITHUB_EVENT_NAME:-}" != schedule || "${GITHUB_REF:-}" != refs/heads/main || "${NIGHTLY_SUITE:-}" != plane-owner ]]; then
      echo 'Full owner tests require the central scheduled plane-owner suite' >&2
      exit 2
    fi
    test_selection=()
    ;;
  *) echo 'Unknown owner test scope' >&2; exit 2 ;;
esac
