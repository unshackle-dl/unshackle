from __future__ import annotations

import requests

from unshackle.core.config import config
from unshackle.core.providers._base import ExternalIds, MetadataProvider, MetadataResult, strip_year, title_ratio


class TMDBProvider(MetadataProvider):
    """TMDB (The Movie Database) metadata provider."""

    NAME = "tmdb"
    REQUIRES_KEY = True
    ID_KIND = "tmdb"
    BASE_URL = "https://api.themoviedb.org/3"

    def is_available(self) -> bool:
        return bool(config.tmdb_api_key)

    @property
    def api_key(self) -> str:
        return config.tmdb_api_key

    def search(self, title: str, year: int | None, kind: str) -> MetadataResult | None:
        """Find a title by name; a title first out in `year` wins a tie.

        On /search/tv, `year` matches every episode air date and `first_air_date_year` only the first one,
        so `year` finds a series from a service that gives the year of a later season.
        """
        search_title = strip_year(title)
        self.log.debug("Searching TMDB for %r (%s, %s)", search_title, kind, year)

        params: dict[str, str | int] = {"api_key": self.api_key, "query": search_title}
        if year is not None:
            params["year"] = year

        try:
            r = self.session.get(f"{self.BASE_URL}/search/{kind}", params=params, timeout=30)
            r.raise_for_status()
            results = r.json().get("results") or []
            self.log.debug("TMDB returned %d results", len(results))
            if not results:
                return None
        except requests.RequestException as exc:
            self.log.warning("Failed to search TMDB for %s: %s", title, exc)
            return None

        best_key = (0.0, False)
        best_id: int | None = None
        best_title: str | None = None
        for result in results:
            first_aired = result.get("release_date") or result.get("first_air_date") or ""
            year_matches = first_aired[:4] == str(year)
            candidates = [
                result.get("title"),
                result.get("name"),
                result.get("original_title"),
                result.get("original_name"),
            ]
            candidates = [c for c in candidates if c]

            for candidate in candidates:
                key = (title_ratio(search_title, candidate), year_matches)
                if key > best_key:
                    best_key = key
                    best_id = result.get("id")
                    best_title = candidate

        self.log.debug("Best candidate ratio %.2f for %r (ID %s)", best_key[0], best_title, best_id)

        if best_id is None:
            first = results[0]
            best_id = first.get("id")
            best_title = first.get("title") or first.get("name")

        if best_id is None:
            return None

        detail = self.fetch_detail(best_id, kind)
        ext_raw = self.fetch_external_ids_raw(best_id, kind)

        date = (detail or {}).get("release_date") or (detail or {}).get("first_air_date")
        result_year = int(date[:4]) if date and len(date) >= 4 and date[:4].isdigit() else None

        ext = ExternalIds(
            imdb_id=ext_raw.get("imdb_id") if ext_raw else None,
            tmdb_id=best_id,
            tmdb_kind=kind,
            tvdb_id=ext_raw.get("tvdb_id") if ext_raw else None,
        )

        return MetadataResult(
            title=best_title,
            year=result_year,
            kind=kind,
            external_ids=ext,
            original_language=(detail or {}).get("original_language"),
            source="tmdb",
            raw={"detail": detail or {}, "external_ids": ext_raw or {}},
        )

    def get_by_id(self, provider_id: int | str, kind: str) -> MetadataResult | None:
        detail = self.fetch_detail(int(provider_id), kind)
        if not detail:
            return None

        title = detail.get("title") or detail.get("name")
        date = detail.get("release_date") or detail.get("first_air_date")
        year = int(date[:4]) if date and len(date) >= 4 and date[:4].isdigit() else None

        return MetadataResult(
            title=title,
            year=year,
            kind=kind,
            external_ids=ExternalIds(tmdb_id=int(provider_id), tmdb_kind=kind),
            original_language=detail.get("original_language"),
            source="tmdb",
            raw=detail,
        )

    def get_external_ids(self, provider_id: int | str, kind: str) -> ExternalIds:
        raw = self.fetch_external_ids_raw(int(provider_id), kind)
        if not raw:
            return ExternalIds(tmdb_id=int(provider_id), tmdb_kind=kind)
        return ExternalIds(
            imdb_id=raw.get("imdb_id"),
            tmdb_id=int(provider_id),
            tmdb_kind=kind,
            tvdb_id=raw.get("tvdb_id"),
        )

    def find_by_imdb_id(self, imdb_id: str, kind: str) -> ExternalIds | None:
        """Look up TMDB/TVDB IDs from an IMDB ID using TMDB's /find endpoint.

        When the requested kind has no results, unshackle tries the other kind, so the
        returned tmdb_kind can differ from the kind asked for. Returns None if the request fails or
        nothing matches.
        """
        self.log.debug("Looking up IMDB ID %s on TMDB", imdb_id)
        try:
            r = self.session.get(
                f"{self.BASE_URL}/find/{imdb_id}",
                params={"api_key": self.api_key, "external_source": "imdb_id"},
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
        except requests.RequestException as exc:
            self.log.debug("TMDB find by IMDB ID failed: %s", exc)
            return None

        if kind == "movie":
            results = data.get("movie_results") or []
        else:
            results = data.get("tv_results") or []

        if not results:
            fallback_key = "tv_results" if kind == "movie" else "movie_results"
            results = data.get(fallback_key) or []
            if results:
                kind = "tv" if kind == "movie" else "movie"

        if not results:
            self.log.debug("No TMDB results found for IMDB ID %s", imdb_id)
            return None

        match = results[0]
        tmdb_id = match.get("id")
        if not tmdb_id:
            return None

        self.log.debug("TMDB find -> ID %s (%s) for IMDB %s", tmdb_id, kind, imdb_id)

        ext_raw = self.fetch_external_ids_raw(tmdb_id, kind)

        return ExternalIds(
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            tmdb_kind=kind,
            tvdb_id=ext_raw.get("tvdb_id") if ext_raw else None,
        )

    def fetch_detail(self, tmdb_id: int, kind: str) -> dict | None:
        try:
            r = self.session.get(
                f"{self.BASE_URL}/{kind}/{tmdb_id}",
                params={"api_key": self.api_key},
                timeout=30,
            )
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            self.log.debug("Failed to fetch TMDB detail: %s", exc)
            return None

    def fetch_external_ids_raw(self, tmdb_id: int, kind: str) -> dict | None:
        try:
            r = self.session.get(
                f"{self.BASE_URL}/{kind}/{tmdb_id}/external_ids",
                params={"api_key": self.api_key},
                timeout=30,
            )
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            self.log.debug("Failed to fetch TMDB external IDs: %s", exc)
            return None
