package com.adtran.at.sdn4j.yang;

import lombok.NonNull;

/// Hidden companion of {@link YangName}, hosting its value-based implementation behind {@link YangName#of(String)}.
///
final class YangNames {

    private YangNames() {
    }

    /// Create a value-based {@link YangName} for the given string.
    ///
    /// @param name The YANG identifier string.
    ///
    static @NonNull YangName of(final @NonNull String name) {
        return new StringAdapter(name);
    }

    /// Adapts a {@link String} to {@link YangName}.
    ///
    /// Equality and hash code derive from the adapted string.
    ///
    /// @param get The adapted YANG identifier string.
    ///
    private record StringAdapter(@NonNull String get) implements YangName {

        /// {@inheritDoc}
        ///
        @Override
        public @NonNull String toString() {
            return this.get;
        }
    }
}
