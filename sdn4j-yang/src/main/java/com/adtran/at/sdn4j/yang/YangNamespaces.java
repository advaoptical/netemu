package com.adtran.at.sdn4j.yang;

import java.net.URI;

import lombok.NonNull;

/// Hidden companion of {@link YangNamespace}, hosting its value-based implementation behind
/// {@link YangNamespace#of(URI)}.
///
final class YangNamespaces {

    private YangNamespaces() {
    }

    /// Create a value-based {@link YangNamespace} for the given URI.
    ///
    /// @param uri The namespace URI.
    ///
    static @NonNull YangNamespace of(final @NonNull URI uri) {
        return new UriAdapter(uri);
    }

    /// Adapts a {@link URI} to {@link YangNamespace}.
    ///
    /// Equality and hash code derive from the adapted URI.
    ///
    /// @param uri The adapted namespace URI.
    ///
    private record UriAdapter(@NonNull URI uri) implements YangNamespace {

        /// {@inheritDoc}
        ///
        @Override
        public @NonNull String toString() {
            return this.uri.toString();
        }
    }
}
