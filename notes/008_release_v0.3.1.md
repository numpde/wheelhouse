# Wheelhouse v0.3.1

Prior locks supply compatible version preferences across dependency-group changes. The current project, selected groups and issued constraints remain authoritative; adding a group can add packages, and removing it drops packages no longer needed. Prior artifact identities never replace fresh metadata and hash admission.

This removes a restriction that prevented ordinary shared-provider cutovers from reusing their previous complete selections. No provider-specific lock conversion or discarded seed is required.
