# Copyright (C) 2026 Jonas Brehmer

"""Choose slides from the synchronized playback library."""

from collections import defaultdict
from datetime import date
import random
import time


class Rotation:
    def __init__(self, history):
        self.started = history.get("started", 0)
        self.seen = set(history.get("seen", []))
        self.live_event = history.get("live_event")
        self.live_position = history.get("live_position", 0)
        self.regular = []
        self.live = None
        self.burst = 0

    def history(self):
        return {
            "started": self.started, "seen": sorted(self.seen),
            "live_event": self.live_event, "live_position": self.live_position,
        }

    def choose_regular(self, photos, events, settings):
        now = time.time()
        if now >= self.started + settings["cycle_hours"] * 3600:
            self.started = now
            self.seen.clear()
        favorites = [photo for photo in photos if photo["votes"]]
        others = [photo for photo in photos if not photo["votes"]]
        unseen_favorites = [photo for photo in favorites if photo["id"] not in self.seen]
        unseen_others = [photo for photo in others if photo["id"] not in self.seen]
        use_favorites = bool(favorites) and (not unseen_others or random.random() < .9)
        if use_favorites:
            pool = unseen_favorites or favorites
            if not unseen_favorites:
                self.seen.difference_update(photo["id"] for photo in favorites)
        else:
            pool = unseen_others or others
            if not unseen_others:
                self.seen.difference_update(photo["id"] for photo in others)
        previous = self.regular[0] if self.regular else None
        pool = [photo for photo in pool if photo["id"] != previous] or pool
        grouped = defaultdict(list)
        for photo in pool:
            grouped[photo["event_id"]].append(photo)
        newest = max(date.fromisoformat(events[photo["event_id"]]["date"]) for photo in photos)
        weights = []
        for event_id in grouped:
            event = events[event_id]
            days = (newest - date.fromisoformat(event["date"])).days
            recency = max(.1, 2 ** (-days / 30)) if settings["favor_recent"] else 1
            weights.append(event["weight"] * recency)
        event_id = random.choices(list(grouped), weights=weights)[0]
        choices = grouped[event_id]
        anchor = random.choices(choices, weights=[1 + photo["votes"] for photo in choices])[0]
        self.regular = [anchor["id"]]
        if settings["layout"] != "single":
            companions = [photo for photo in photos if photo["event_id"] == event_id and photo != anchor]
            random.shuffle(companions)
            companions.sort(key=lambda photo: photo["id"] in self.seen)
            self.regular.extend(photo["id"] for photo in companions[:settings["grid_size"] - 1])
        self.seen.update(self.regular)

    def play(self, manifest, available, request):
        settings = manifest["settings"]
        events = {event["id"]: event for event in manifest["events"]}
        photos = {photo["id"]: photo for photo in manifest["photos"] if available(photo["image"])}
        self.regular = [photo_id for photo_id in self.regular if photo_id in photos]
        source = next((event["id"] for event in events.values() if event["live"]), None)
        if source != self.live_event:
            self.live_event = source
            self.live_position = max((photo["position"] for photo in manifest["photos"] if photo["event_id"] == source), default=0)
            self.live = None
            self.burst = 0
        current = request.get("current")
        advanced = request.get("advance") is True
        had_live = self.live is not None
        if self.live not in photos or (current == self.live and advanced):
            self.live = None
        if self.live is None and self.burst < 5:
            arrivals = sorted(
                (photo for photo in manifest["photos"] if photo["event_id"] == source and photo["position"] > self.live_position),
                key=lambda photo: photo["position"],
            )
            if arrivals and arrivals[0]["id"] in photos and (self.regular or len(photos) > 1):
                photo = arrivals[0]
                self.live = photo["id"]
                self.live_position = photo["position"]
                self.burst += 1
                self.seen.add(self.live)
        if not self.live:
            if advanced and current in self.regular:
                self.burst = 0
            if photos and (not self.regular or (advanced and not had_live and current in self.regular)):
                self.choose_regular(list(photos.values()), events, settings)
        selected = self.live or (self.regular[0] if self.regular else None)
        photo = photos.get(selected)
        event = events[photo["event_id"]] if photo else None
        board = None
        if photo and not self.live and settings["layout"] != "single":
            album = [item for item in photos.values() if item["event_id"] == event["id"]]
            small_album = len(album) <= settings["grid_size"]
            tiles = album if small_album else [photos[photo_id] for photo_id in self.regular[:settings["grid_size"]]
                                                if photos[photo_id]["event_id"] == event["id"]]
            hold = small_album and len(album) == len(photos) and self.burst < 5
            board = {"name": event["name"], "hold": hold, "logo": event["logo"] if available(event["logo"]) else None,
                     "tiles": [{"id": tile["id"], "url": tile["tile"] if available(tile["tile"]) else tile["image"]} for tile in tiles]}
        return {
            "photo_id": selected, "photo_url": photo["image"] if photo else None,
            "current_allowed": current in photos and (not request.get("live") or current == self.live),
            "visible_tiles": [tile for tile in request.get("visible_tiles", []) if tile in photos],
            "backdrop_allowed": request.get("backdrop") in photos,
            "revision": settings["config_revision"], "rotation_degrees": settings["rotation_degrees"],
            "layout": settings["layout"], "live": self.live is not None, "board": board,
            "seconds": event["live_seconds"] if self.live else settings["slide_seconds"],
            "has_assignments": bool(events),
            "event_qr": {"corner": settings["event_qr_corner"], "url": event["qr"]} if event and available(event["qr"]) else None,
        }
