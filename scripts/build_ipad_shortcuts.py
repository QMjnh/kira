"""Build generic unsigned workflows. Sign each for 'anyone' before serving it from web/shortcuts."""

import argparse
import plistlib
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5


def identifier(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"kira:shortcuts/{name}")).upper()


def action(kind: str, **parameters) -> dict:
    return {"WFWorkflowActionIdentifier": f"is.workflow.actions.{kind}", "WFWorkflowActionParameters": parameters}


def attachment(value: dict) -> dict:
    return {"Value": value, "WFSerializationType": "WFTextTokenAttachment"}


def text(value: dict, suffix: str = "") -> dict:
    return {
        "Value": {"string": "\ufffc" + suffix, "attachmentsByRange": {"{0, 1}": value}},
        "WFSerializationType": "WFTextTokenString",
    }


def output(name: str, label: str) -> dict:
    return {"Type": "ActionOutput", "OutputUUID": identifier(name), "OutputName": label}


SHORTCUT_INPUT = {"Type": "ExtensionInput"}
REPEAT_ITEM = {"Type": "Variable", "VariableName": "Repeat Item"}
CONNECTION_FILE = "Kira-Return.txt"
ORIGIN_PATTERN = (
    r"\Ahttp://(?:10\.[0-9]{1,3}|192\.168|172\.(?:1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[0-9]{1,3}"
    r":[0-9]{1,5}/"
)
RETURN_PATTERN = ORIGIN_PATTERN + r"api/ipad/receive\?token=[a-f0-9]{64}&format=text\z"
CLEANUP_PATTERN = ORIGIN_PATTERN + r"api/ipad/replace\?token=[a-f0-9]{64}\z"
CLEANUP_FILE = "Kira-Cleanup.txt"


def as_text(source: dict) -> dict:
    source["Aggrandizements"] = [
        {"Type": "WFCoercionVariableAggrandizement", "CoercionItemClass": "WFStringContentItem"}
    ]
    return text(source)


def saved_address() -> list[dict]:
    # All workflows use the default Shortcuts folder. A missing file is normal on first run.
    return [
        action(
            "documentpicker.open",
            WFGetFilePath=CONNECTION_FILE,
            WFFileErrorIfNotFound=False,
            WFShowFilePicker=False,
            UUID=identifier("connection-file"),
        ),
        action("gettext", WFTextActionText=as_text(output("connection-file", "File")), UUID=identifier("saved")),
    ]


def validate_address(source: dict) -> list[dict]:
    missing = identifier("missing")
    return [
        action("text.match", WFMatchTextPattern=RETURN_PATTERN, text=text(source), UUID=identifier("match")),
        action(
            "conditional",
            GroupingIdentifier=missing,
            WFControlFlowMode=0,
            WFCondition=101,
            WFInput={"Type": "Variable", "Variable": attachment(output("match", "Matches"))},
        ),
        action("showresult", Text="Open Kira on the iPad and tap Connect for uploads, then try again."),
        action("exit"),
        action("conditional", GroupingIdentifier=missing, WFControlFlowMode=2, UUID=identifier("checked")),
    ]


def import_photos(*, apple_photos: bool = False) -> list[dict]:
    group = identifier("imports")
    changed = identifier("address-changed")
    connect = identifier("connect-only")
    address = output("address", "Text")
    photo = attachment(output("photo", "Contents of URL"))
    save_actions = (
        [
            action("unzip", WFArchive=photo, UUID=identifier("photos-files")),
            action("savetocameraroll", WFInput=attachment(output("photos-files", "Files"))),
        ]
        if apple_photos
        else [action("lightroom.import", WFInput=photo, applyPreset=False)]
    )
    return [
        # Request the upload-only URL separately so older shortcuts still get a plain list of photos.
        action(
            "downloadurl", WFURL=text(SHORTCUT_INPUT, "&format=return"), WFHTTPMethod="GET", UUID=identifier("return")
        ),
        action("gettext", WFTextActionText=as_text(output("return", "Contents of URL")), UUID=identifier("address")),
        *validate_address(address),
        *saved_address(),
        action(
            "conditional",
            GroupingIdentifier=changed,
            WFControlFlowMode=0,
            WFCondition=5,
            WFInput={"Type": "Variable", "Variable": attachment(address)},
            WFConditionalActionString=text(output("saved", "Text")),
        ),
        action("geturlcomponent", WFURL=text(address), WFURLComponent="Host", UUID=identifier("host")),
        action(
            "alert",
            WFAlertActionTitle="Send Lightroom edits to this Kira PC?",
            WFAlertActionMessage=text(output("host", "Host")),
            WFAlertActionCancelButtonShown=True,
        ),
        action(
            "documentpicker.save",
            WFInput=attachment(address),
            WFAskWhereToSave=False,
            WFFileDestinationPath=CONNECTION_FILE,
            WFSaveFileOverwrite=True,
        ),
        action("conditional", GroupingIdentifier=changed, WFControlFlowMode=2, UUID=identifier("connected")),
        action("text.match", WFMatchTextPattern="&connect=1$", text=text(SHORTCUT_INPUT), UUID=identifier("connect")),
        action(
            "conditional",
            GroupingIdentifier=connect,
            WFControlFlowMode=0,
            WFCondition=100,
            WFInput={"Type": "Variable", "Variable": attachment(output("connect", "Matches"))},
        ),
        action("showresult", Text="Connected. In Lightroom, share your edits with Send to Kira."),
        action("exit"),
        action("conditional", GroupingIdentifier=connect, WFControlFlowMode=2, UUID=identifier("ready")),
        action(
            "downloadurl",
            WFURL=text(SHORTCUT_INPUT, "&destination=photos&mode=chunks" if apple_photos else ""),
            WFHTTPMethod="GET",
            UUID=identifier("queue"),
        ),
        action(
            "repeat.each",
            GroupingIdentifier=group,
            WFControlFlowMode=0,
            WFInput=attachment(output("queue", "Contents of URL")),
        ),
        action("downloadurl", WFURL=text(REPEAT_ITEM), WFHTTPMethod="GET", UUID=identifier("photo")),
        *save_actions,
        action("downloadurl", WFURL=text(REPEAT_ITEM), WFHTTPMethod="POST", WFHTTPBodyType="JSON"),
        action("repeat.each", GroupingIdentifier=group, WFControlFlowMode=2, UUID=identifier("imported")),
    ]


def save_new_export() -> list[dict]:
    """Save the shared file only after Kira accepts a new version. Keep the receipt as the loop output."""
    group = identifier("new-export")
    receipt = output("receipt", "Text")
    return [
        action("gettext", WFTextActionText=as_text(output("upload", "Contents of URL")), UUID=identifier("receipt")),
        action("text.match", WFMatchTextPattern=r"\ASaved ", text=text(receipt), UUID=identifier("accepted")),
        action(
            "conditional",
            GroupingIdentifier=group,
            WFControlFlowMode=0,
            WFCondition=100,
            WFInput={"Type": "Variable", "Variable": attachment(output("accepted", "Matches"))},
        ),
        action("savetocameraroll", WFInput=attachment(REPEAT_ITEM)),
        action("gettext", WFTextActionText=text(receipt, " · Added to Photos")),
        action("conditional", GroupingIdentifier=group, WFControlFlowMode=1),
        action("gettext", WFTextActionText=text(receipt)),
        action("conditional", GroupingIdentifier=group, WFControlFlowMode=2, UUID=identifier("save-result")),
    ]


def return_edits(*, save_to_photos: bool = False) -> list[dict]:
    group = identifier("edits")
    address = output("saved", "Text")
    return [
        *saved_address(),
        *validate_address(address),
        action("repeat.each", GroupingIdentifier=group, WFControlFlowMode=0, WFInput=attachment(SHORTCUT_INPUT)),
        action(
            "downloadurl",
            WFURL=text(address, "&photos=1" if save_to_photos else ""),
            WFHTTPMethod="POST",
            WFHTTPBodyType="File",
            WFRequestVariable=attachment(REPEAT_ITEM),
            **({"UUID": identifier("upload")} if save_to_photos else {}),
        ),
        *(save_new_export() if save_to_photos else []),
        action("repeat.each", GroupingIdentifier=group, WFControlFlowMode=2, UUID=identifier("receipts")),
        action("showresult", Text=text(output("receipts", "Repeat Results"))),
    ]


def cleanup_photos() -> list[dict]:
    """Fast batch replacement: one indexed Photos query, server-side match, chunked ZIP save, one Delete."""

    def ref(key):
        return output(key, "Text")

    def string(key, value):
        return action("gettext", WFTextActionText=value, UUID=identifier(key))

    def branch(key, value, condition, yes, no=None, compare=None):
        params = {"WFConditionalActionString": compare} if compare is not None else {}
        group = identifier(key + "-group")
        actions = [
            action(
                "conditional",
                GroupingIdentifier=group,
                WFControlFlowMode=0,
                WFCondition=condition,
                WFInput={"Type": "Variable", "Variable": attachment(value)},
                **params,
            ),
            *yes,
        ]
        if no is not None:
            actions += [action("conditional", GroupingIdentifier=group, WFControlFlowMode=1), *no]
        actions.append(action("conditional", GroupingIdentifier=group, WFControlFlowMode=2, UUID=identifier(key)))
        return actions

    def equal(key, source, expected, yes, no=None):
        return branch(key, ref(source), 4, yes, no, expected)

    def stop(message):
        return [action("showresult", Text=message), action("exit")]

    def dict_text(source: dict, dict_key: str, out_key: str) -> list[dict]:
        return [
            action(
                "getvalueforkey",
                WFInput=attachment(source),
                WFGetDictionaryValueType="Value",
                WFDictionaryKey=dict_key,
                UUID=identifier(out_key + "-field"),
            ),
            string(out_key, text(output(out_key + "-field", "Dictionary Value"))),
        ]

    def count(key, value):
        return [
            action("count", Input=attachment(value), WFCountType="Items", UUID=identifier(key + "-n")),
            string(key, text(output(key + "-n", "Count"))),
        ]

    def json_body(fields: dict[str, dict]) -> dict:
        return {
            "Value": {
                "WFDictionaryFieldValueItems": [
                    {
                        "WFItemType": 0,
                        "WFKey": {"Value": {"string": key}, "WFSerializationType": "WFTextTokenString"},
                        "WFValue": value,
                    }
                    for key, value in fields.items()
                ]
            },
            "WFSerializationType": "WFDictionaryFieldValue",
        }

    # The upload-only URL is never used for downloading edits. Cache a separately
    # scoped URL from Safari, so subsequent runs also work from the Shortcuts app.
    verify = "Open Kira on your paired iPad and tap Update Photos once to connect this shortcut."
    connection = [
        *saved_address(),
        *validate_address(ref("saved")),
        string("launch", text(SHORTCUT_INPUT)),
        *branch(
            "choose-url",
            ref("launch"),
            100,
            [string("from-browser", text(ref("launch")))],
            [
                action(
                    "documentpicker.open",
                    WFGetFilePath=CLEANUP_FILE,
                    WFFileErrorIfNotFound=False,
                    WFShowFilePicker=False,
                    UUID=identifier("cleanup-file"),
                ),
                string("from-file", as_text(output("cleanup-file", "File"))),
            ],
        ),
        string("requested", text(output("choose-url", "If Result"))),
        action(
            "text.match",
            WFMatchTextPattern=CLEANUP_PATTERN,
            text=text(ref("requested")),
            UUID=identifier("cleanup-url"),
        ),
        *branch("invalid", output("cleanup-url", "Matches"), 101, stop(verify)),
        action("text.match", WFMatchTextPattern=ORIGIN_PATTERN, text=text(ref("saved")), UUID=identifier("origin")),
        *branch(
            "paired",
            ref("requested"),
            8,
            [action("nothing")],
            stop("PC address changed. Use Connect for uploads, then Update Photos on the iPad page."),
            text(output("origin", "Matches")),
        ),
        action("downloadurl", WFURL=text(ref("requested")), WFHTTPMethod="GET", UUID=identifier("plan")),
        *branch(
            "cache",
            ref("launch"),
            100,
            [
                action(
                    "documentpicker.save",
                    WFInput=attachment(ref("requested")),
                    WFAskWhereToSave=False,
                    WFFileDestinationPath=CLEANUP_FILE,
                    WFSaveFileOverwrite=True,
                )
            ],
        ),
    ]

    plan = output("plan", "Contents of URL")
    start_date = output("start-date", "Date")
    end_date = output("end-date", "Date")
    window = output("window", "Photos")

    # One single SQLite-indexed Date Taken range query (never scans the whole library by Name).
    window_filters = [
        {
            "Operator": 1003,
            "Property": "Date Taken",
            "Removable": True,
            "Values": {
                "Date": attachment(start_date),
                "AnotherDate": attachment(end_date),
            },
        },
        {"Operator": 4, "Property": "Is Favorite", "Removable": True, "Values": {"Unit": 4, "Bool": False}},
        {"Operator": 4, "Property": "Is Hidden", "Removable": True, "Values": {"Unit": 4, "Bool": False}},
        {
            "Operator": 4,
            "Property": "Media Type",
            "Removable": True,
            "Values": {
                "Unit": 4,
                "Enumeration": {"Value": "Image", "WFSerializationType": "WFStringSubstitutableState"},
            },
        },
    ]

    def extract_column(prop: str, key: str, *, iso_date: bool = False) -> list[dict]:
        source = output(key + "-list", prop)
        if iso_date:
            source["Aggrandizements"] = [
                {
                    "Type": "WFDateFormatVariableAggrandizement",
                    "WFDateFormatStyle": "ISO 8601",
                    "WFISO8601IncludeTime": True,
                }
            ]
        return [
            action(
                "properties.images",
                WFInput=attachment(window),
                WFContentItemPropertyName=prop,
                UUID=identifier(key + "-list"),
            ),
            action("text.combine", text=attachment(source), WFTextSeparator="New Lines", UUID=identifier(key)),
        ]

    matched = output("matched", "Contents of URL")
    indices = output("indices", "Dictionary Value")
    chunks = output("chunks", "Dictionary Value")
    chunk_files = output("chunk-files", "Files")
    chunk_saved = output("chunk-saved", "Saved Photo Media")
    originals = output("originals", "Repeat Results")

    download_chunks = [
        action(
            "repeat.each",
            GroupingIdentifier=identifier("chunks-group"),
            WFControlFlowMode=0,
            WFInput=attachment(chunks),
        ),
        action("downloadurl", WFURL=text(REPEAT_ITEM), WFHTTPMethod="GET", UUID=identifier("chunk-zip")),
        action(
            "unzip",
            WFArchive=attachment(output("chunk-zip", "Contents of URL")),
            UUID=identifier("chunk-files"),
        ),
        *count("expected-count", chunk_files),
        *equal("empty-chunk", "expected-count", "0", stop("Stopped: downloaded batch was empty. Nothing was deleted.")),
        action("savetocameraroll", WFInput=attachment(chunk_files), UUID=identifier("chunk-saved")),
        *count("saved-count", chunk_saved),
        *branch(
            "save-mismatch",
            ref("saved-count"),
            5,
            stop("Stopped: could not save all edited photos to Photos. Nothing was deleted."),
            compare=text(ref("expected-count")),
        ),
        action("repeat.each", GroupingIdentifier=identifier("chunks-group"), WFControlFlowMode=2, UUID=identifier("chunks-done")),
        action(
            "downloadurl",
            WFURL=text(ref("done-url"), "&stage=saved"),
            WFHTTPMethod="POST",
            WFHTTPBodyType="JSON",
        ),
    ]

    return [
        *connection,
        *dict_text(plan, "match_url", "match-url"),
        *branch(
            "no-pending",
            ref("match-url"),
            101,
            stop("No pending photos. Open Kira’s iPad page for results or to recheck skipped photos."),
        ),
        *dict_text(plan, "start", "start"),
        *dict_text(plan, "end", "end"),
        action(
            "date",
            WFDateActionMode="Specified Date",
            WFDateActionDate=text(ref("start")),
            UUID=identifier("start-date"),
        ),
        action(
            "date",
            WFDateActionMode="Specified Date",
            WFDateActionDate=text(ref("end")),
            UUID=identifier("end-date"),
        ),
        action("nothing"),
        action(
            "filter.photos",
            WFContentItemSortProperty="Date Taken",
            WFContentItemSortOrder="Oldest First",
            WFContentItemFilter={
                "WFSerializationType": "WFContentPredicateTableTemplate",
                "Value": {
                    "WFActionParameterFilterPrefix": 1,
                    "WFContentPredicateBoundedDate": False,
                    "WFActionParameterFilterTemplates": window_filters,
                },
            },
            UUID=identifier("window"),
        ),
        *branch(
            "no-window",
            window,
            101,
            stop("No eligible photos found in that date range. Nothing deleted."),
        ),
        *extract_column("Name", "names"),
        *extract_column("Width", "widths"),
        *extract_column("Height", "heights"),
        *extract_column("File Extension", "exts"),
        *extract_column("Date Taken", "dates", iso_date=True),
        action(
            "downloadurl",
            WFURL=text(ref("match-url")),
            WFHTTPMethod="POST",
            WFHTTPBodyType="JSON",
            WFJSONValues=json_body(
                {
                    "names": text(output("names", "Combined Text")),
                    "widths": text(output("widths", "Combined Text")),
                    "heights": text(output("heights", "Combined Text")),
                    "exts": text(output("exts", "Combined Text")),
                    "dates": text(output("dates", "Combined Text")),
                }
            ),
            UUID=identifier("matched"),
        ),
        action(
            "getvalueforkey",
            WFInput=attachment(matched),
            WFGetDictionaryValueType="Value",
            WFDictionaryKey="indices",
            UUID=identifier("indices"),
        ),
        action(
            "getvalueforkey",
            WFInput=attachment(matched),
            WFGetDictionaryValueType="Value",
            WFDictionaryKey="chunks",
            UUID=identifier("chunks"),
        ),
        *dict_text(matched, "done_url", "done-url"),
        *dict_text(matched, "summary", "summary"),
        *branch("no-matches", indices, 101, stop(text(ref("summary")))),
        *branch("has-chunks", chunks, 100, download_chunks),
        action(
            "repeat.each",
            GroupingIdentifier=identifier("collect-group"),
            WFControlFlowMode=0,
            WFInput=attachment(indices),
        ),
        action(
            "getitemfromlist",
            WFInput=attachment(window),
            WFItemSpecifier="Item At Index",
            WFItemIndex=attachment(REPEAT_ITEM),
            UUID=identifier("picked"),
        ),
        action(
            "repeat.each",
            GroupingIdentifier=identifier("collect-group"),
            WFControlFlowMode=2,
            UUID=identifier("originals"),
        ),
        *count("orig-count", originals),
        action("previewdocument", WFInput=attachment(originals)),
        action(
            "alert",
            WFAlertActionTitle=text(ref("orig-count"), " originals to move to Recently Deleted?"),
            WFAlertActionMessage="Only the originals just previewed will be removed. Their edited versions are already saved in Photos. Deletion syncs through iCloud Photos. Kira keeps both files.",
            WFAlertActionCancelButtonShown=True,
        ),
        action("deletephotos", photos=attachment(originals)),
        action(
            "downloadurl",
            WFURL=text(ref("done-url"), "&stage=verified"),
            WFHTTPMethod="POST",
            WFHTTPBodyType="JSON",
        ),
        action("showresult", Text=text(ref("orig-count"), " originals moved to Recently Deleted.")),
    ]


def build(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, actions in [
        ("Kira Photos", import_photos(apple_photos=True)),
        ("Kira Import", import_photos()),
        ("Send to Kira", return_edits()),
        ("Kira + Photos", return_edits(save_to_photos=True)),
        ("Kira Cleanup", cleanup_photos()),
    ]:
        share = name in {"Send to Kira", "Kira + Photos"}
        workflow = {
            "WFWorkflowName": name,
            "WFWorkflowClientVersion": "2600.0.5",
            "WFWorkflowMinimumClientVersion": 900,
            "WFWorkflowMinimumClientVersionString": "900",
            "WFWorkflowIcon": {
                "WFWorkflowIconGlyphNumber": 59708 if share else 59693,
                "WFWorkflowIconStartColor": 463140863,
            },
            "WFWorkflowHasShortcutInputVariables": True,
            "WFWorkflowInputContentItemClasses": (
                ["WFImageContentItem", "WFGenericFileContentItem"]
                if share
                else ["WFStringContentItem", "WFURLContentItem"]
            ),
            "WFWorkflowTypes": ["ActionExtension"] if share else [],
            "WFWorkflowImportQuestions": [],
            "WFWorkflowOutputContentItemClasses": [],
            "WFWorkflowActions": actions,
        }
        (folder / f"{name}.shortcut").write_bytes(plistlib.dumps(workflow, fmt=plistlib.FMT_BINARY))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
