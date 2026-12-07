# A throwaway Jenkins for tests/integration/test_jenkins_declarative_linter_live.py: the
# official LTS image (jenkins/jenkins:lts, core 2.580.3, resolved 2026-12-07) pinned by digest,
# with exactly the plugins a generated Jenkinsfile lists, each at a pinned version
# (plugins.txt). Built and run only in CI, by the jenkins-declarative-linter job of
# .github/workflows/integration-emulated-heavy.yml.
#
# The setup wizard is off, so this Jenkins has no authentication: it is meant to live a few
# minutes on a CI runner's loopback address and to lint files this repository generated.
# Never publish it or run it anywhere else.
FROM jenkins/jenkins:lts@sha256:161ec15b027ea80911256552191034bf2aaede1aa39dd06ca1fef60d9b585be5

ENV JAVA_OPTS="-Djenkins.install.runSetupWizard=false"

COPY plugins.txt /usr/share/jenkins/ref/plugins.txt
# --latest false: a plugin's required dependencies at the minimum versions it states, so the
# pinned list below is the whole input (jenkinsci/plugin-installation-manager-tool).
RUN jenkins-plugin-cli --plugin-file /usr/share/jenkins/ref/plugins.txt --latest false
