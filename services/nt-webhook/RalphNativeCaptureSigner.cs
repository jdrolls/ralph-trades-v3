// Fixed HMAC signer for the reserved #1617 native pre-action capture.
// The key is provisioned separately; this source never creates or logs it.
using System;
using System.Collections.Generic;
using System.IO;
using System.Globalization;
using System.Linq;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace NinjaTrader.NinjaScript.AddOns
{
    internal static class RalphNativeCaptureSigner
    {
        internal const string KeyId = "ralph-native-copier-1617-v1";
        private const string KeyPath = @"C:\ProgramData\RalphSharedConsole\native-observer\native-observer.key";
        private const int KeyLength = 32;

        internal static string Sign(JObject payload)
        {
            if (payload == null || payload.Property("signature") != null)
                throw new InvalidOperationException();
            byte[] key = ReadProtectedKey();
            try
            {
                byte[] data = Encoding.UTF8.GetBytes(Canonical(payload));
                using (HMACSHA256 hmac = new HMACSHA256(key))
                    return BitConverter.ToString(hmac.ComputeHash(data)).Replace("-", "").ToLowerInvariant();
            }
            finally { Array.Clear(key, 0, key.Length); }
        }

        internal static string DigestRoster(IEnumerable<string> nativeNames, string durableIntentId,
                                            string executionClaimId, string nonce)
        {
            Guid intent;
            Guid claim;
            if (nativeNames == null || !Guid.TryParseExact(durableIntentId, "D", out intent) ||
                !String.Equals(intent.ToString("D"), durableIntentId, StringComparison.Ordinal) ||
                !Guid.TryParseExact(executionClaimId, "D", out claim) ||
                !String.Equals(claim.ToString("D"), executionClaimId, StringComparison.Ordinal) ||
                nonce == null || nonce.Length != 32 || nonce.Any(ch => !((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))))
                throw new InvalidOperationException();
            byte[] key = ReadProtectedKey();
            try
            {
                string[] names = nativeNames.ToArray();
                if (names.Length < 1 || names.Length > 1024 ||
                    names.Any(name => String.IsNullOrEmpty(name) || name.Any(ch => ch < 0x20 || ch > 0x7e)) ||
                    names.Distinct(StringComparer.Ordinal).Count() != names.Length)
                    throw new InvalidOperationException();
                List<string> tokens = new List<string>();
                byte[] prefix = Encoding.ASCII.GetBytes("ralph-copier-native-roster-v1\0" +
                    durableIntentId + "\0" + executionClaimId + "\0" + nonce + "\0");
                foreach (string name in names.OrderBy(value => value, StringComparer.Ordinal))
                {
                    byte[] nameBytes = Encoding.UTF8.GetBytes(name);
                    byte[] input = new byte[prefix.Length + nameBytes.Length];
                    Buffer.BlockCopy(prefix, 0, input, 0, prefix.Length);
                    Buffer.BlockCopy(nameBytes, 0, input, prefix.Length, nameBytes.Length);
                    using (HMACSHA256 hmac = new HMACSHA256(key))
                        tokens.Add(BitConverter.ToString(hmac.ComputeHash(input)).Replace("-", "").ToLowerInvariant());
                }
                byte[] digestInput = Encoding.ASCII.GetBytes(String.Join("\n", tokens));
                using (SHA256 sha = SHA256.Create())
                    return BitConverter.ToString(sha.ComputeHash(digestInput)).Replace("-", "").ToLowerInvariant();
            }
            finally { Array.Clear(key, 0, key.Length); }
        }

        private static byte[] ReadProtectedKey()
        {
            string directory = Path.GetDirectoryName(KeyPath);
            FileAttributes directoryAttributes = File.GetAttributes(directory);
            if ((directoryAttributes & FileAttributes.Directory) != FileAttributes.Directory ||
                (directoryAttributes & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException();
            RequireProtectedAcl(Directory.GetAccessControl(directory));
            FileAttributes attributes = File.GetAttributes(KeyPath);
            if ((attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidOperationException();
            FileInfo info = new FileInfo(KeyPath);
            if (info.Length != KeyLength) throw new InvalidOperationException();
            RequireProtectedAcl(File.GetAccessControl(KeyPath));
            byte[] value = new byte[KeyLength];
            using (FileStream stream = new FileStream(KeyPath, FileMode.Open, FileAccess.Read, FileShare.None))
            {
                int offset = 0;
                while (offset < value.Length)
                {
                    int count = stream.Read(value, offset, value.Length - offset);
                    if (count <= 0) throw new InvalidOperationException();
                    offset += count;
                }
                if (stream.ReadByte() != -1) throw new InvalidOperationException();
            }
            return value;
        }

        private static void RequireProtectedAcl(FileSystemSecurity security)
        {
            SecurityIdentifier system = new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
            SecurityIdentifier admins = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
            SecurityIdentifier owner = (SecurityIdentifier)security.GetOwner(typeof(SecurityIdentifier));
            if (!owner.Equals(system)) throw new InvalidOperationException();
            AuthorizationRuleCollection rules = security.GetAccessRules(true, true, typeof(SecurityIdentifier));
            HashSet<string> allowed = new HashSet<string>(StringComparer.Ordinal);
            foreach (FileSystemAccessRule rule in rules)
            {
                SecurityIdentifier sid = (SecurityIdentifier)rule.IdentityReference;
                int required = (int)FileSystemRights.FullControl;
                if (rule.AccessControlType != AccessControlType.Allow ||
                    (((int)rule.FileSystemRights & required) != required) ||
                    (!sid.Equals(system) && !sid.Equals(admins)))
                    throw new InvalidOperationException();
                allowed.Add(sid.Value);
            }
            if (rules.Count != 2 || allowed.Count != 2 ||
                !allowed.Contains(system.Value) || !allowed.Contains(admins.Value))
                throw new InvalidOperationException();
        }

        private static string Canonical(JToken token)
        {
            JObject obj = token as JObject;
            if (obj != null)
            {
                IEnumerable<JProperty> properties = obj.Properties().OrderBy(p => p.Name, StringComparer.Ordinal);
                return "{" + String.Join(",", properties.Select(p =>
                    JsonConvert.ToString(p.Name) + ":" + Canonical(p.Value))) + "}";
            }
            JArray array = token as JArray;
            if (array != null)
                return "[" + String.Join(",", array.Select(Canonical)) + "]";
            if (token == null || token.Type == JTokenType.Null) return "null";
            return token.ToString(Formatting.None);
        }
    }
}
