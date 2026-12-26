"""Plumbing shared by the driving packages (trips, places, sorting, settings).

Pure helpers only: unit conversions, push helpers and cursors. Nothing here imports a feature
package, so any of them can import from here without an import cycle.
"""
