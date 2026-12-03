import CryptoKit
import Foundation

// Test entry point only. The production helper can sign only with a Secure Enclave key.
@main
struct OpenSSHSignatureTest {
    static func main() throws {
        let key = P256.Signing.PrivateKey()
        let payload = FileHandle.standardInput.readDataToEndOfFile()
        print(SSHSignature.publicLine(key.publicKey))
        let signature = try SSHSignature.armor(payload, publicKey: key.publicKey, sign: key.signature)
        print(String(decoding: signature, as: UTF8.self), terminator: "")
    }
}
