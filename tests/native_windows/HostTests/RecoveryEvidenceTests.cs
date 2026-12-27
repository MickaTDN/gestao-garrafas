using System.Text.Json;
using GVA;

internal static class RecoveryEvidenceTests
{
    internal static void Verify(string root)
    {
        const string instance = "01234567-89ab-cdef-0123-456789abcdef";
        string fingerprint = new('a', 64);
        var anchor = RecoveryEvidence.OriginAnchor(instance.ToUpperInvariant(), fingerprint.ToUpperInvariant());
        string anchorPath = Path.Combine(root, "origin.json");
        string json = JsonSerializer.Serialize(anchor);
        File.WriteAllText(anchorPath, json);
        Check(RecoveryEvidence.ImportOriginAnchor(anchorPath) == new RecoveryOriginAnchor(instance, fingerprint));
        using var encoded = JsonDocument.Parse(json);
        Check(encoded.RootElement.GetProperty("instance").GetString() == instance);
        Check(encoded.RootElement.GetProperty("sha256").GetString() == fingerprint);
        Refuses(() => RecoveryEvidence.OriginAnchor("not-a-uuid", fingerprint));
        Refuses(() => RecoveryEvidence.OriginAnchor(instance, new string('g', 64)));
        File.WriteAllText(anchorPath, json.Replace("\"sha256\":", "\"instance\":"));
        Refuses(() => RecoveryEvidence.ImportOriginAnchor(anchorPath));
        File.WriteAllText(anchorPath, new string('x', 4097));
        Refuses(() => RecoveryEvidence.ImportOriginAnchor(anchorPath));

        string receiptPath = Path.Combine(root, "history.sig");
        string signature = Convert.ToBase64String(new byte[71]);
        File.WriteAllText(receiptPath, signature + "\r\n");
        using var approval = JsonDocument.Parse(JsonSerializer.Serialize(
            new RecoveryApprovalRequest(RecoveryEvidence.ImportHistoricalReceipt(receiptPath))));
        Check(approval.RootElement.GetProperty("confirmed_identity_history").GetBoolean());
        Check(approval.RootElement.GetProperty("historical_receipt").GetString() == signature);
        using var withoutReceipt = JsonDocument.Parse(JsonSerializer.Serialize(new RecoveryApprovalRequest(null)));
        Check(!withoutReceipt.RootElement.TryGetProperty("historical_receipt", out _));
        File.WriteAllText(receiptPath, "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----");
        Refuses(() => RecoveryEvidence.ImportHistoricalReceipt(receiptPath));
        Console.WriteLine("PASS: recovery evidence input, request fields and optional receipt");
    }

    static void Check(bool ok)
    {
        if (!ok) throw new InvalidOperationException("Recovery evidence request regression.");
    }

    static void Refuses(Action action)
    {
        try { action(); }
        catch (InvalidDataException) { return; }
        throw new InvalidOperationException("Invalid evidence input was accepted.");
    }
}
