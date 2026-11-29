"""NEXORA automatic video editing: structured timeline -> animated ASS text -> resumable ffmpeg segments -> mixed audio -> MP4.

Everything is rendered by NEXORA's own ffmpeg engine. Nothing here talks to, imitates or reverse engineers CapCut; the CapCut
package is a set of ordinary media/caption files a person can import by hand (see packaging.py and capcut_status()).
"""
VERSION = 1
