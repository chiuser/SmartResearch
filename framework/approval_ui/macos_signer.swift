import CryptoKit
import Foundation
import LocalAuthentication
import Security

struct SigningFailure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

// OpenSSH PROTOCOL.sshsig uses RFC 4251 strings and mpints.
enum SSHSignature {
    static let magic = Data("SSHSIG".utf8)
    static let namespace = field("skill-release")
    static let algorithm = "ecdsa-sha2-nistp256"

    static func uint32(_ value: Int) -> Data {
        withUnsafeBytes(of: UInt32(value).bigEndian) { Data($0) }
    }

    static func field(_ data: Data) -> Data { uint32(data.count) + data }
    static func field(_ string: String) -> Data { field(Data(string.utf8)) }

    static func mpint(_ bytes: Data.SubSequence) -> Data {
        var magnitude = Data(bytes.drop(while: { $0 == 0 }))
        if let first = magnitude.first, first & 0x80 != 0 { magnitude.insert(0, at: 0) }
        return field(magnitude)
    }

    static func publicBlob(_ key: P256.Signing.PublicKey) -> Data {
        field(algorithm) + field("nistp256") + field(key.x963Representation)
    }

    static func publicLine(_ key: P256.Signing.PublicKey) -> String {
        algorithm + " " + publicBlob(key).base64EncodedString()
    }

    static func armor(_ payload: Data, publicKey: P256.Signing.PublicKey,
                      sign: (Data) throws -> P256.Signing.ECDSASignature) throws -> Data {
        let header = namespace + field(Data()) + field("sha512")
        let raw = try sign(magic + header + field(Data(SHA512.hash(data: payload)))).rawRepresentation
        let components = mpint(raw.prefix(32)) + mpint(raw.suffix(32))
        let signature = field(algorithm) + field(components)
        let blob = magic + uint32(1) + field(publicBlob(publicKey)) + header + field(signature)
        let base64 = blob.base64EncodedString(options: [.lineLength64Characters, .endLineWithLineFeed])
        return Data(("-----BEGIN SSH SIGNATURE-----\n" + base64 + "\n-----END SSH SIGNATURE-----\n").utf8)
    }
}

#if !SIGNATURE_TEST
@main
struct MacSigner {
    struct Enrollment: Encodable {
        let public_key: String
        let sealed_key: String
    }

    struct Decision: Decodable {
        let proposal: String
        let skill: String
        let stage: String
        let decision: String
        let reviewer: String

        var reason: String {
            let action = decision == "reject" ? "拒绝补丁" : (stage == "candidate" ? "同意进入验证" : "批准发布")
            let name = skill.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }
            let skillName = String(String.UnicodeScalarView(name).prefix(60))
            return "\(action) · \(skillName) · \(proposal.prefix(8))"
        }

        var isValid: Bool {
            reviewer == "operator" && ["approve", "reject"].contains(decision)
                && ["candidate", "release"].contains(stage)
                && proposal.count == 32 && proposal.allSatisfy { $0.isASCII && $0.isHexDigit }
        }
    }

    static func main() async {
        let args = Array(CommandLine.arguments.dropFirst())
        do {
            if args == ["available"] {
                print(SecureEnclave.isAvailable ? "true" : "false")
                return
            }
            guard SecureEnclave.isAvailable else { throw SigningFailure("本机不支持 Secure Enclave 签名。") }
            let context = LAContext()
            context.touchIDAuthenticationAllowableReuseDuration = 0
            defer { context.invalidate() }

            if args == ["enroll"] {
                let confirmed = try await context.evaluatePolicy(
                    .deviceOwnerAuthentication, localizedReason: "绑定本机的 Skill 补丁审批身份。"
                )
                guard confirmed else { throw SigningFailure("本机身份未绑定。") }
                guard let access = SecAccessControlCreateWithFlags(
                    nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly, [.privateKeyUsage, .userPresence], nil
                ) else { throw SigningFailure("无法为签名密钥配置系统确认。") }
                let key = try SecureEnclave.P256.Signing.PrivateKey(
                    compactRepresentable: false, accessControl: access, authenticationContext: context
                )
                let identity = Enrollment(public_key: SSHSignature.publicLine(key.publicKey),
                                          sealed_key: key.dataRepresentation.base64EncodedString())
                FileHandle.standardOutput.write(try JSONEncoder().encode(identity))
                return
            }

            guard args.count == 2, args[0] == "sign" else { throw SigningFailure("未知签名操作。") }
            let payload = FileHandle.standardInput.readDataToEndOfFile()
            let decision = try JSONDecoder().decode(Decision.self, from: payload)
            guard decision.isValid else { throw SigningFailure("本机只签署已选定的 Skill 补丁决定。") }
            context.localizedReason = decision.reason
            let keyData = try Data(contentsOf: URL(fileURLWithPath: args[1]))
            let key = try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: keyData, authenticationContext: context)
            let signature = try SSHSignature.armor(payload, publicKey: key.publicKey, sign: key.signature)
            FileHandle.standardOutput.write(signature)
        } catch {
            let message = (error as? SigningFailure)?.errorDescription
                ?? "系统未完成签名，审批未登记。请检查系统提示后重试。"
            FileHandle.standardError.write(Data((message + "\n").utf8))
            exit(1)
        }
    }
}
#endif
