"""Hybrid civic event ranking.

Install numpy, onnxruntime, and tokenizers. Supply the directories containing
model.onnx and tokenizer.json for all-MiniLM-L6-v2 and
cross-encoder/ms-marco-MiniLM-L-6-v2 to HybridRanker, then pass it as ranker=
to event_retrieval.search_events. Reuse the ranker across searches.
"""
from collections import Counter, defaultdict
from threading import Lock
from html import unescape
from math import isfinite, log
from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from event_retrieval import (keyword_evidence, keyword_query_groups, keyword_query_terms,
                             phrase, topic_words)

DEFAULT_MIN_RELEVANCE = -5.0
RERANK_SHORTLIST_SIZE = 24


class Model:
    def __init__(self, directory, length):
        directory = Path(directory)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(str(directory / "model.onnx"), sess_options=options, providers=["CPUExecutionProvider"])
        self.inputs = [item.name for item in self.session.get_inputs()]
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=length)
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("[PAD]"), pad_token="[PAD]")

    def run(self, items):
        tokens = self.tokenizer.encode_batch(items)
        inputs = {
            "input_ids": np.array([t.ids for t in tokens], dtype=np.int64),
            "attention_mask": np.array([t.attention_mask for t in tokens], dtype=np.int64),
            "token_type_ids": np.array([t.type_ids for t in tokens], dtype=np.int64),
        }
        output = self.session.run(None, {key: inputs[key] for key in self.inputs})[0]
        return output, inputs["attention_mask"]

    def embed(self, items):
        embeddings = []
        for offset in range(0, len(items), 32):
            hidden, mask = self.run(items[offset:offset + 32])
            vectors = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
            embeddings.append(vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12))
        return np.vstack(embeddings)


def plain(value):
    return " ".join(unescape(value or "").split())


def bm25(token_lists, query):
    document_counts = [Counter(tokens) for tokens in token_lists]
    avg_length = np.mean([len(tokens) for tokens in token_lists]) or 1
    scores = np.zeros(len(token_lists))
    for term in keyword_query_terms(query):
        df = sum(term in counts for counts in document_counts)
        if not df:
            continue
        idf = log(1 + (len(token_lists) - df + 0.5) / (df + 0.5))
        for i, counts in enumerate(document_counts):
            count = counts[term]
            if count:
                scores[i] += idf * count * 2.2 / (count + 1.2 * (0.25 + 0.75 * len(token_lists[i]) / avg_length))
    return scores


def series_key(event):
    """Group repeated dates at the same place for the same organizer."""
    organizer = phrase(event.get("organizer"))
    location = phrase(
        event.get("street_address") or event.get("venue_name")
        or event.get("location_text") or event.get("borough")
    )
    if not organizer and not location:
        return (event["event_id"],)
    return phrase(event["title"]), organizer, location


def occurrence_options(events):
    """Return distinct eligible time slots in chronological order."""
    fields = ("start_date", "start_time", "end_date", "end_time", "timezone")
    options = {}
    for event in sorted(events, key=lambda e: (
        e["start_date"], e["start_time"] or "99:99", e["event_id"]
    )):
        schedule = tuple(event[field] for field in fields)
        options.setdefault(schedule, {
            "event_id": event["event_id"],
            **{field: event[field] for field in fields},
            "registration_url": event["registration_url"],
        })
    return list(options.values())


class HybridRanker:
    """Recommend up to eight distinct events, each with eligible time slots."""

    def __init__(
        self, encoder_dir, reranker_dir=None, *, min_relevance=DEFAULT_MIN_RELEVANCE,
        topical_query=None,
    ):
        if not isfinite(min_relevance):
            raise ValueError("min_relevance must be finite")
        self.encoder = Model(encoder_dir, 256)
        self.reranker = Model(reranker_dir, 384) if reranker_dir is not None else None
        self.min_relevance = min_relevance
        self.topical_query = topical_query
        self._vectors = {}
        self._cache_lock = Lock()

    def _embed_documents(self, documents):
        # Reuse individual vectors across overlapping searches and filter changes.
        with self._cache_lock:
            missing = [text for text in documents if text not in self._vectors]
            if missing:
                missing.sort(key=len)
                self._vectors.update(zip(missing, self.encoder.embed(missing)))
            result = {text: self._vectors[text] for text in documents}
            while len(self._vectors) > 4096:
                del self._vectors[next(iter(self._vectors))]
            return result

    def __call__(self, query, events, limit):
        return self.rank_candidates(query, events, min(limit, 8))

    def rank_candidates(self, query, events, limit):
        """Expose ranked backups for hard filters that run after scoring."""
        if not events or not limit:
            return []
        if not query.strip():
            series = defaultdict(list)
            key_order = []
            for event in events:
                key = series_key(event)
                if key not in series:
                    key_order.append(key)
                series[key].append(event)
            results = []
            for key in key_order:
                occurrences = sorted(series[key], key=lambda e: (
                    e["start_date"], e["start_time"] or "99:99", e["event_id"]))
                event = dict(occurrences[0], score=0.0)
                options = occurrence_options(occurrences)
                event["occurrences"] = options
                event["occurrence_count"] = len(options)
                results.append(event)
            return results[:limit]
        topic = (self.topical_query(query) if self.topical_query else query) or query
        topic = topic.strip() or query
        documents = tuple(
            f'{plain(e["title"])}. {plain(e["description"])}' for e in events
        )
        unique_documents = tuple(dict.fromkeys(documents))
        vectors = self._embed_documents(unique_documents)
        groups = keyword_query_groups(topic)
        # The full topic provides context. Encode alternative phrases together
        # so one relevant alternative can survive a broad rewrite.
        compound = [group for group in groups if len(group) > 1]
        # A bare word alongside a phrase may inherit its qualifier. Keep it
        # in the full query without treating it as an independent match.
        evidence_groups = compound or groups
        alternatives = [" ".join(group) for group in evidence_groups[:8]] if len(groups) > 1 else []
        query_texts = [topic, *alternatives]
        query_embeddings = self._embed_documents(query_texts)
        query_vectors = np.stack([query_embeddings[text] for text in query_texts])
        similarities = np.stack([vectors[document] for document in documents]) @ query_vectors.T
        semantic = similarities[:, 0]
        if alternatives:
            semantic = np.maximum(semantic, 0.25 * semantic
                                  + 0.75 * similarities[:, 1:].max(axis=1))
        titles = [topic_words(event["title"]) for event in events]
        descriptions = [topic_words(event["description"]) for event in events]
        title_evidence = np.array([keyword_evidence(evidence_groups, tokens) for tokens in titles])
        detail_evidence = np.array([keyword_evidence(evidence_groups, tokens) for tokens in descriptions])
        lexical = (2 * bm25(titles, topic) + bm25(descriptions, topic))
        lexical *= 2 * title_evidence + detail_evidence

        keys = [series_key(e) for e in events]
        series = defaultdict(list)
        for key, event in zip(keys, events):
            series[key].append(event)

        # An isolated word from a phrase gives no keyword corroboration.
        # Purely semantic matches must clear the existing higher cutoff.
        title_match_floor = 1.0 if len(groups) == 1 and len(groups[0]) == 1 else 1.5
        eligible = ((title_evidence >= title_match_floor)
                    | ((lexical > 0) & (semantic >= 0.35))
                    | (semantic >= 0.50))
        fused = Counter()
        representatives = {}
        for scores, weight in ((lexical, 0.4), (semantic, 0.6)):
            seen = set()
            for index in np.argsort(-scores, kind="stable"):
                if not eligible[index] or not isfinite(scores[index]) or scores[index] <= 0:
                    continue
                key = keys[index]
                if key not in seen:
                    seen.add(key)
                    fused[key] += weight / (60 + len(seen))
                    representatives.setdefault(key, int(index))
                if len(seen) == 50:
                    break

        # Check the strength of the evidence on the fused shortlist using the
        # existing embeddings. The default path makes no second model call.
        for key, i in representatives.items():
            fused[key] *= (0.5 + max(0.0, semantic[i])
                           + 0.4 * title_evidence[i] + 0.2 * detail_evidence[i])
        ordered_keys = sorted(fused, key=lambda key: (-fused[key], representatives[key]))
        if self.reranker is None:
            results = [
                dict(events[representatives[key]], score=fused[key])
                for key in ordered_keys[:limit]
            ]
            return self._attach_occurrences(results, series)
        candidates = [representatives[key] for key in ordered_keys[:RERANK_SHORTLIST_SIZE]]

        logits = []
        for offset in range(0, len(candidates), 16):
            pairs = [
                (query, f'{documents[i]} Organizer: {plain(events[i].get("organizer"))}')
                for i in candidates[offset:offset + 16]
            ]
            output, _ = self.reranker.run(pairs)
            logits.extend(output.reshape(-1).tolist())
        ranked = sorted(zip(candidates, logits), key=lambda pair: -pair[1])
        results = [
            dict(events[i], score=score)
            for i, score in ranked
            if isfinite(score) and score > self.min_relevance
        ][:limit]
        return self._attach_occurrences(results, series)

    @staticmethod
    def _attach_occurrences(results, series):
        for event in results:
            options = occurrence_options(series[series_key(event)])
            event["occurrences"] = options
            event["occurrence_count"] = len(options)
        return results
