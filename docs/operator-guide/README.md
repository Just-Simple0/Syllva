# Syllva Operator Guide

[한국어](README.ko.md)

This guide is for the person who installs Syllva, configures external providers, runs workers, registers MCP clients, and decides when optional automation is safe to enable.

Syllva 0.1.3 is beta software. Prefer explicit validation and fail-closed operation over making a partially configured system appear ready.

## Current v2 desktop

Start with [Canvas setup and archive verification](lms-sync.md). The provider, worker and MCP references below describe v1.2 or deferred deployment work, not runnable paths in the current app.

## Historical references

1. [Installation](installation.md)
2. [Configuration](configuration.md)
3. [Semester Intake and Notion](intake-and-notion.md)
4. [MCP Clients](mcp-clients.md)
5. [Operations and Recovery](operations.md)

## Operator responsibilities

An operator is responsible for:

- keeping secrets out of the repository, prompts, and client instructions;
- validating exact Drive/Notion/GitHub identities before enabling writes or retrieval;
- keeping worker and MCP credentials separated where required;
- checking the course links and the first Canvas sync in the desktop app;
- leaving any retired external LMS scheduler disabled;
- treating uncertain external write outcomes as reconciliation work, not automatic success;
- preserving human-owned verification/scope decisions.

## Version model

- **Package:** 0.1.3 beta, unpublished.
- **Core behavior protocol:** 1.2, frozen.

Do not infer package maturity from the protocol number.
