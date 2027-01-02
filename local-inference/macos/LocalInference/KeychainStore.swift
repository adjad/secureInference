import Foundation
import Security

enum KeychainError: Error, LocalizedError {
    case invalidValue
    case saveFailed
    case deleteFailed
    case readFailed

    var errorDescription: String? {
        switch self {
        case .invalidValue:
            return "The value could not be encoded."
        case .saveFailed:
            return "macOS Keychain could not save the item."
        case .deleteFailed:
            return "macOS Keychain could not remove the item."
        case .readFailed:
            return "macOS Keychain could not read the item."
        }
    }
}

/// Stores only the client key. It is deliberately not synchronized to iCloud.
enum KeychainStore {
    private static let service = "com.localinference.LocalInference"
    private static let account = "client-api-key"

    private static func query() -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrSynchronizable as String: kCFBooleanFalse,
        ]
    }

    static func save(_ value: String) throws {
        guard let data = value.data(using: .utf8) else {
            throw KeychainError.invalidValue
        }
        var item = query()
        item[kSecValueData as String] = data
        item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        let status = SecItemAdd(item as CFDictionary, nil)
        if status == errSecDuplicateItem {
            // Delete-then-add so accessibility and synchronizable settings
            // are reset rather than inherited from a pre-existing item.
            guard SecItemDelete(query() as CFDictionary) == errSecSuccess else {
                throw KeychainError.saveFailed
            }
            guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else {
                throw KeychainError.saveFailed
            }
        } else {
            guard status == errSecSuccess else {
                throw KeychainError.saveFailed
            }
        }
    }

    static func read() throws -> String? {
        var item = query()
        item[kSecReturnData as String] = true
        item[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(item as CFDictionary, &result)
        if status == errSecItemNotFound {
            return nil
        }
        guard status == errSecSuccess else {
            throw KeychainError.readFailed
        }
        guard let data = result as? Data,
              let value = String(data: data, encoding: .utf8) else {
            throw KeychainError.invalidValue
        }
        return value
    }

    static func delete() throws {
        let status = SecItemDelete(query() as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainError.deleteFailed
        }
    }
}
