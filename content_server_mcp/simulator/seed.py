"""Seed corpus for the simulator.

A realistic-enough tree for a connector test: nested containers, multi-version
documents, renditions, a public node, a group-restricted folder and a node that
one identity cannot see at all. Deliberately generic - no customer, employer or
product names beyond the invented "Northwind" supplier in a file name.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .server import AclEntry, Repository, SimNode

PASSWORD = "sim-password"

# Node ids: 2000 root, 2xxx containers, 3xxx documents.
ROOT = 2000
POLICIES = 2001
CONTRACTS = 2002
ENGINEERING = 2003
HR = 2004
DRAWINGS = 2005
ARCHIVE = 2006
SINGLE_ITEM = 2007


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _pdf(label: str) -> bytes:
    return f"%PDF-1.4\n% simulated rendition: {label}\n".encode()


def _png(label: str) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + label.encode()


def build_repository() -> Repository:
    repository = Repository()
    repository.add_user("admin", PASSWORD, ("Administrators",))
    repository.add_user("alice", PASSWORD, ("Legal",))
    repository.add_user("bob", PASSWORD, ("Engineering",))
    repository.add_user("carol", PASSWORD, ())

    everyone = (
        AclEntry(
            "Administrators",
            "group",
            ("see", "see_contents", "edit_attributes", "edit_permissions"),
        ),
        AclEntry("Legal", "group", ("see", "see_contents")),
        AclEntry("Engineering", "group", ("see", "see_contents")),
    )

    repository.add_node(
        SimNode(
            id=ROOT,
            name="Enterprise",
            type=0,
            subtype=0,
            parent_id=None,
            container=True,
            owner="admin",
            created_at=_days_ago(400),
            modified_at=_days_ago(2),
            acl=everyone,
        )
    )
    repository.add_node(
        SimNode(
            id=POLICIES,
            name="Policies",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=True,
            owner="admin",
            created_at=_days_ago(390),
            modified_at=_days_ago(5),
            acl=everyone,
        )
    )
    repository.add_node(
        SimNode(
            id=CONTRACTS,
            name="Contracts",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=True,
            owner="alice",
            created_at=_days_ago(380),
            modified_at=_days_ago(1),
            acl=(
                AclEntry("Administrators", "group", ("see", "see_contents", "edit_attributes")),
                AclEntry(
                    "alice", "user", ("see", "see_contents", "edit_attributes", "edit_permissions")
                ),
            ),
        )
    )
    repository.add_node(
        SimNode(
            id=ENGINEERING,
            name="Engineering",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=True,
            owner="bob",
            created_at=_days_ago(370),
            modified_at=_days_ago(3),
            acl=(
                AclEntry("Administrators", "group", ("see", "see_contents", "edit_attributes")),
                AclEntry("Engineering", "group", ("see", "see_contents", "edit_attributes")),
            ),
        )
    )
    repository.add_node(
        SimNode(
            id=HR,
            name="HR",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=True,
            owner="admin",
            created_at=_days_ago(360),
            modified_at=_days_ago(4),
            acl=(AclEntry("Administrators", "group", ("see", "see_contents", "edit_attributes")),),
        )
    )
    repository.add_node(
        SimNode(
            id=DRAWINGS,
            name="Drawings",
            type=0,
            subtype=0,
            parent_id=ENGINEERING,
            container=True,
            owner="bob",
            created_at=_days_ago(350),
            modified_at=_days_ago(3),
        )
    )

    # Envelopes the child listing has to survive: a folder with no children and a
    # folder with exactly one. The published schema's ``results.data`` object looks
    # like "one child", and a parser that trusts it would report the second folder
    # as a single node and the first as nothing at all.
    repository.add_node(
        SimNode(
            id=ARCHIVE,
            name="Archive",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=True,
            owner="admin",
            created_at=_days_ago(340),
            modified_at=_days_ago(9),
            acl=everyone,
        )
    )
    repository.add_node(
        SimNode(
            id=SINGLE_ITEM,
            name="Single Item",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=True,
            owner="admin",
            created_at=_days_ago(330),
            modified_at=_days_ago(8),
            acl=everyone,
        )
    )

    # Documents -----------------------------------------------------------------
    repository.add_node(
        SimNode(
            id=3001,
            name="Records Retention Policy 2026.pdf",
            type=144,
            subtype=0,
            parent_id=POLICIES,
            container=False,
            owner="admin",
            description="Retention periods per record class.",
            created_at=_days_ago(200),
            modified_at=_days_ago(30),
        )
    )
    repository.add_version(
        3001,
        name="Records Retention Policy 2026.pdf",
        size=184_320,
        mime_type="application/pdf",
        created_by="admin",
        created_at=_days_ago(200),
        renditions={
            "pdf": ("application/pdf", _pdf("retention v1")),
            "thumb": ("image/png", _png("retention v1 thumb")),
        },
    )
    repository.add_version(
        3001,
        name="Records Retention Policy 2026.pdf",
        size=190_120,
        mime_type="application/pdf",
        created_by="admin",
        created_at=_days_ago(30),
        renditions={
            "pdf": ("application/pdf", _pdf("retention v2")),
            "thumb": ("image/png", _png("retention v2 thumb")),
        },
    )

    repository.add_node(
        SimNode(
            id=3002,
            name="Information Security Policy.pdf",
            type=144,
            subtype=0,
            parent_id=POLICIES,
            container=False,
            owner="admin",
            description="Access control, encryption and incident handling.",
            created_at=_days_ago(180),
            modified_at=_days_ago(45),
        )
    )
    repository.add_version(
        3002,
        name="Information Security Policy.pdf",
        size=98_400,
        mime_type="application/pdf",
        created_by="admin",
        created_at=_days_ago(45),
        renditions={"pdf": ("application/pdf", _pdf("infosec"))},
    )

    repository.add_node(
        SimNode(
            id=3003,
            name="Supplier Agreement - Northwind.pdf",
            type=144,
            subtype=0,
            parent_id=CONTRACTS,
            container=False,
            owner="alice",
            description="Master supply agreement, renews annually.",
            created_at=_days_ago(150),
            modified_at=_days_ago(1),
        )
    )
    repository.add_version(
        3003,
        name="Supplier Agreement - Northwind.pdf",
        size=402_112,
        mime_type="application/pdf",
        created_by="alice",
        created_at=_days_ago(1),
        renditions={"pdf": ("application/pdf", _pdf("northwind agreement"))},
    )

    repository.add_node(
        SimNode(
            id=3004,
            name="Maintenance Contract 2025.docx",
            type=144,
            subtype=0,
            parent_id=CONTRACTS,
            container=False,
            owner="alice",
            created_at=_days_ago(120),
            modified_at=_days_ago(20),
        )
    )
    repository.add_version(
        3004,
        name="Maintenance Contract 2025.docx",
        size=64_512,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        created_by="alice",
        created_at=_days_ago(20),
        renditions={"pdf": ("application/pdf", _pdf("maintenance contract"))},
    )

    repository.add_node(
        SimNode(
            id=3005,
            name="Pump Station P-12 Drawing.dwg",
            type=144,
            subtype=0,
            parent_id=ENGINEERING,
            container=False,
            owner="bob",
            created_at=_days_ago(100),
            modified_at=_days_ago(10),
        )
    )
    repository.add_version(
        3005,
        name="Pump Station P-12 Drawing.dwg",
        size=1_204_224,
        mime_type="application/acad",
        created_by="bob",
        created_at=_days_ago(10),
        renditions={"pdf": ("application/pdf", _pdf("pump station drawing"))},
    )

    repository.add_node(
        SimNode(
            id=3006,
            name="Site Plan Rev C.pdf",
            type=144,
            subtype=0,
            parent_id=DRAWINGS,
            container=False,
            owner="bob",
            created_at=_days_ago(90),
            modified_at=_days_ago(7),
        )
    )
    repository.add_version(
        3006,
        name="Site Plan Rev C.pdf",
        size=2_097_152,
        mime_type="application/pdf",
        created_by="bob",
        created_at=_days_ago(7),
        renditions={"pdf": ("application/pdf", _pdf("site plan"))},
    )

    repository.add_node(
        SimNode(
            id=3007,
            name="Salary Bands 2026.xlsx",
            type=144,
            subtype=0,
            parent_id=HR,
            container=False,
            owner="admin",
            description="Restricted: HR only.",
            created_at=_days_ago(60),
            modified_at=_days_ago(4),
        )
    )
    repository.add_version(
        3007,
        name="Salary Bands 2026.xlsx",
        size=48_128,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        created_by="admin",
        created_at=_days_ago(4),
        renditions={"pdf": ("application/pdf", _pdf("salary bands"))},
    )

    repository.add_node(
        SimNode(
            id=3009,
            name="Only Item.pdf",
            type=144,
            subtype=0,
            parent_id=SINGLE_ITEM,
            container=False,
            owner="admin",
            created_at=_days_ago(80),
            modified_at=_days_ago(12),
        )
    )
    repository.add_version(
        3009,
        name="Only Item.pdf",
        size=12_288,
        mime_type="application/pdf",
        created_by="admin",
        created_at=_days_ago(12),
        renditions={"pdf": ("application/pdf", _pdf("only item"))},
    )

    # A hidden node: 26.4 leaves these out of a child listing unless the caller
    # passes show_hidden, which is exactly the difference between "hidden" and
    # "deleted" that the mirror has to get right.
    repository.add_node(
        SimNode(
            id=3010,
            name="Draft Policy (hidden).pdf",
            type=144,
            subtype=0,
            parent_id=POLICIES,
            container=False,
            owner="admin",
            created_at=_days_ago(40),
            modified_at=_days_ago(11),
            hidden=True,
        )
    )
    repository.add_version(
        3010,
        name="Draft Policy (hidden).pdf",
        size=8_192,
        mime_type="application/pdf",
        created_by="admin",
        created_at=_days_ago(11),
        renditions={"pdf": ("application/pdf", _pdf("draft policy"))},
    )

    repository.add_node(
        SimNode(
            id=3008,
            name="Company Directory.pdf",
            type=144,
            subtype=0,
            parent_id=ROOT,
            container=False,
            owner="admin",
            description="Publicly readable directory.",
            created_at=_days_ago(50),
            modified_at=_days_ago(6),
            acl=(AclEntry("public", "public", ("see", "see_contents")),),
        )
    )
    repository.add_version(
        3008,
        name="Company Directory.pdf",
        size=32_768,
        mime_type="application/pdf",
        created_by="admin",
        created_at=_days_ago(6),
        renditions={"pdf": ("application/pdf", _pdf("directory"))},
    )

    return repository
