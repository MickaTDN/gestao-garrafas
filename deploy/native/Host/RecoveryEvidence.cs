using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace GVA;

internal sealed record RecoveryOriginAnchor(
    [property: JsonPropertyName("instance")] string Instance,
    [property: JsonPropertyName("sha256")] string Sha256);

internal sealed record RecoveryApprovalRequest(
    [property: JsonPropertyName("historical_receipt"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    string? HistoricalReceipt)
{
    [JsonPropertyName("confirmed_identity_history")]
    public bool ConfirmedIdentityHistory => true;
}

// This only parses request inputs. The existing recovery CLI decides whether
// the proof matches the backup, destination and operation.
internal static class RecoveryEvidence
{
    internal static RecoveryOriginAnchor OriginAnchor(string instance, string sha256)
    {
        string fingerprint = sha256.Trim();
        if (!Guid.TryParseExact(instance.Trim(), "D", out var id) ||
            fingerprint.Length != 64 || !fingerprint.All(Uri.IsHexDigit))
            throw new InvalidDataException("Indique o UUID da instalação de origem e a impressão digital SHA-256 com 64 dígitos hexadecimais.");
        return new(id.ToString("D"), fingerprint.ToLowerInvariant());
    }

    internal static RecoveryOriginAnchor ImportOriginAnchor(string path)
    {
        using var document = JsonDocument.Parse(ReadSmallText(path));
        string? instance = null, sha256 = null;
        if (document.RootElement.ValueKind != JsonValueKind.Object)
            throw new InvalidDataException("O ficheiro da âncora deve conter instance e sha256.");
        foreach (var field in document.RootElement.EnumerateObject()) {
            if (field.Value.ValueKind != JsonValueKind.String)
                throw new InvalidDataException("Os campos da âncora devem ser texto.");
            switch (field.Name) {
            case "instance" when instance == null: instance = field.Value.GetString(); break;
            case "sha256" when sha256 == null: sha256 = field.Value.GetString(); break;
            default: throw new InvalidDataException("O ficheiro da âncora contém campos inesperados ou duplicados.");
            }
        }
        return OriginAnchor(instance ?? "", sha256 ?? "");
    }

    internal static string ImportHistoricalReceipt(string path)
    {
        string signature = ReadSmallText(path).Trim();
        // A P-256 DER signature fits comfortably in this bound. Reject private
        // key files and other text before passing the signature to the CLI.
        if (signature.Length is 0 or > 100 ||
            !Convert.TryFromBase64String(signature, new byte[75], out _) ||
            signature.Any(char.IsWhiteSpace))
            throw new InvalidDataException("Selecione um ficheiro de texto com a assinatura do recibo histórico em Base64.");
        return signature;
    }

    static string ReadSmallText(string path)
    {
        using var stream = File.OpenRead(path);
        var buffer = new byte[4097];
        int length = stream.ReadAtLeast(buffer, buffer.Length, throwOnEndOfStream: false);
        if (length == buffer.Length)
            throw new InvalidDataException("O ficheiro de prova excede o tamanho permitido de 4 KiB.");
        return new UTF8Encoding(false, true).GetString(buffer, 0, length).TrimStart('\ufeff');
    }
}
